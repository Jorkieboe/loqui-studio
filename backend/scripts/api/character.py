import os
import json
import shutil
from fastapi import APIRouter, HTTPException, UploadFile, File
from fastapi.responses import FileResponse, JSONResponse
from ruamel.yaml import YAML
from scripts.services.llm_service import LLMServiceError
from scripts.utils.config import BACKEND_DIR, ASSETS_DIR, CHARACTERS_DIR, RAG_SCHEMES_DIR, format_error_for_client
from scripts.utils.helpers import is_empty_pov, extract_chunk_id_and_text

router = APIRouter()

def get_yaml_parser():
    yaml = YAML(typ='rt')  # Round-trip preserves comments and ordering
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096  # High width to avoid line wrapping

    # Custom representer for block-style strings
    def represent_literal_string(dumper, data):
        if '\n' in data:
            return dumper.represent_scalar('tag:yaml.org,2002:str', data, style='|')
        return dumper.represent_scalar('tag:yaml.org,2002:str', data)

    yaml.Representer.add_representer(str, represent_literal_string)
    return yaml

def init_assets():
    os.makedirs(CHARACTERS_DIR, exist_ok=True)
    os.makedirs(RAG_SCHEMES_DIR, exist_ok=True)

    example_dir = os.path.join(CHARACTERS_DIR, "example")
    if not os.path.exists(example_dir):
        os.makedirs(example_dir, exist_ok=True)

        # Default info.json
        info_data = {
            "id": "example",
            "name": "Example Character",
            "description": "An example blueprint character.",
            "tags": ["RAG", "Historical"],
            "language": "en",
            "color": "#4caf50",
            "avatar": "/api/characters/item/example/avatar",
            "idle_timeout_seconds": 300,
            "rag": {
                "ragScheme": "example_scheme",
                "pov": "example_pov",
                "chunksize": 4
            }
        }
        with open(os.path.join(example_dir, "info.json"), "w", encoding="utf-8") as f:
            json.dump(info_data, f, indent=2)

        # Default prompts.yaml
        prompts_yaml_content = """# Character Prompts Configuration
base_prompt: |
  You are an example character. Speak with clarity. Keep answers short (max 40 words).
do:
  - Speak with clarity.
don't:
  - Break character.
context:
  setting: "An empty room."
  personality: "Helpful and concise."
  background: "Created as an illustrative blueprint."
  role: "Demonstrate character features."
var_prompt:
  - id: start
    displayName: Start Session
    node_class: flow
    type: start-node
    next: [target: welcome]
  - id: welcome
    displayName: Welcome Guest
    node_class: prompt
    type: advanced
    goal: "Greet the stranger warmly."
    tone: "Friendly"
    example: "Hello! I am an example character. How can I help you today?"
    follow_up: "What would you like to discuss?"
    ext_info: "disabled"
    need_answer: true
    next: []
"""
        with open(os.path.join(example_dir, "prompts.yaml"), "w", encoding="utf-8") as f:
            f.write(prompts_yaml_content)

        # Default layout.json
        layout_data = {
            "nodes": [
                {
                    "id": "node_start_idx",
                    "label": "start",
                    "node_class": "flow",
                    "type": "start-node",
                    "position": { "x": 150, "y": 100 },
                    "data": {}
                },
                {
                    "id": "node_welcome_idx",
                    "label": "welcome",
                    "node_class": "prompt",
                    "type": "advanced",
                    "position": { "x": 150, "y": 300 },
                    "data": {}
                }
            ],
            "connections": [
                {
                    "id": "conn_01",
                    "source": "node_start_idx",
                    "sourceOutput": "out",
                    "target": "node_welcome_idx",
                    "targetInput": "in",
                    "data": { "label": "" }
                }
            ]
        }
        with open(os.path.join(example_dir, "layout.json"), "w", encoding="utf-8") as f:
            json.dump(layout_data, f, indent=2)

init_assets()

@router.get("/rag-schemes")
async def list_rag_schemes():
    from scripts.services.rag_service import get_available_rag_schemes
    return {"schemes": get_available_rag_schemes()}

@router.get("/rag-schemes/{scheme_id}/metadata")
async def get_rag_scheme_metadata(scheme_id: str):
    from scripts.services.rag_service import get_scheme_metadata_catalog
    return get_scheme_metadata_catalog(scheme_id)

@router.get("")
async def list_characters():
    characters = []
    if not os.path.exists(CHARACTERS_DIR):
        return characters

    for folder in os.listdir(CHARACTERS_DIR):
        if folder == "example":
            continue
        folder_path = os.path.join(CHARACTERS_DIR, folder)
        if os.path.isdir(folder_path):
            info_file = os.path.join(folder_path, "info.json")
            if os.path.exists(info_file):
                try:
                    with open(info_file, "r", encoding="utf-8") as f:
                        characters.append(json.load(f))
                except Exception:
                    pass
    return characters

def _read_character_config(char_dir: str, wrap_http_errors: bool = False) -> dict:
    info_file = os.path.join(char_dir, "info.json")
    prompts_file = os.path.join(char_dir, "prompts.yaml")
    layout_file = os.path.join(char_dir, "layout.json")

    info_data = {}
    prompts_data = {}
    layout_data = {}

    if os.path.exists(info_file):
        try:
            with open(info_file, "r", encoding="utf-8") as f:
                info_data = json.load(f)
        except Exception as e:
            if wrap_http_errors:
                raise HTTPException(status_code=500, detail=f"Failed to read info.json: {str(e)}")
            raise

    if os.path.exists(prompts_file):
        try:
            yaml = get_yaml_parser()
            with open(prompts_file, "r", encoding="utf-8") as f:
                prompts_data = yaml.load(f)
        except Exception as e:
            if wrap_http_errors:
                raise HTTPException(status_code=500, detail=f"Failed to parse prompts.yaml: {str(e)}")
            raise

    if os.path.exists(layout_file):
        try:
            with open(layout_file, "r", encoding="utf-8") as f:
                layout_data = json.load(f)
        except Exception as e:
            if wrap_http_errors:
                raise HTTPException(status_code=500, detail=f"Failed to read layout.json: {str(e)}")
            raise

    return {
        "info": info_data,
        "prompts": prompts_data,
        "layout": layout_data
    }

@router.get("/item/{char_id}")
async def get_character(char_id: str):
    char_dir = os.path.join(CHARACTERS_DIR, char_id)
    if not os.path.exists(char_dir):
        raise HTTPException(status_code=404, detail="Character not found")
    return _read_character_config(char_dir, wrap_http_errors=True)

@router.post("/item/{char_id}")
async def save_character(char_id: str, payload: dict):
    char_dir = os.path.join(CHARACTERS_DIR, char_id)
    os.makedirs(char_dir, exist_ok=True)

    info_data = payload.get("info", {})
    prompts_data = payload.get("prompts", {})
    layout_data = payload.get("layout", {})

    if "id" not in info_data:
        info_data["id"] = char_id

    info_file = os.path.join(char_dir, "info.json")
    prompts_file = os.path.join(char_dir, "prompts.yaml")
    layout_file = os.path.join(char_dir, "layout.json")

    try:
        temp_info_file = info_file + ".tmp"
        with open(temp_info_file, "w", encoding="utf-8") as f:
            json.dump(info_data, f, indent=2)

        temp_layout_file = layout_file + ".tmp"
        with open(temp_layout_file, "w", encoding="utf-8") as f:
            json.dump(layout_data, f, indent=2)

        temp_prompts_file = prompts_file + ".tmp"
        yaml = get_yaml_parser()
        with open(temp_prompts_file, "w", encoding="utf-8") as f:
            yaml.dump(prompts_data, f)

        os.replace(temp_info_file, info_file)
        os.replace(temp_layout_file, layout_file)
        os.replace(temp_prompts_file, prompts_file)

    except Exception as e:
        for file_path in [info_file + ".tmp", layout_file + ".tmp", prompts_file + ".tmp"]:
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass
        raise HTTPException(status_code=500, detail=f"Failed to write configuration files: {str(e)}")

    return {"status": "success", "message": "Character saved successfully"}

@router.get("/item/{char_id}/avatar")
async def get_avatar(char_id: str):
    char_dir = os.path.join(CHARACTERS_DIR, char_id)
    if not os.path.exists(char_dir):
        raise HTTPException(status_code=404, detail="Character not found")

    avatar_file = os.path.join(char_dir, "avatar.png")
    if os.path.exists(avatar_file):
        return FileResponse(avatar_file)

    raise HTTPException(status_code=404, detail="Avatar image not found")

@router.post("/item/{char_id}/avatar")
async def upload_avatar(char_id: str, file: UploadFile = File(...)):
    char_dir = os.path.join(CHARACTERS_DIR, char_id)
    if not os.path.exists(char_dir):
        raise HTTPException(status_code=404, detail="Character not found")

    avatar_file = os.path.join(char_dir, "avatar.png")
    try:
        with open(avatar_file, "wb") as f:
            shutil.copyfileobj(file.file, f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save avatar image: {str(e)}")

    return {"status": "success", "url": f"/api/characters/item/{char_id}/avatar"}

def load_character_config_sync(char_id: str) -> dict:
    char_dir = os.path.join(CHARACTERS_DIR, char_id)
    if not os.path.exists(char_dir):
        raise ValueError(f"Character '{char_id}' not found")
    return _read_character_config(char_dir, wrap_http_errors=False)

@router.post("/test-draft")
async def test_draft(payload: dict):
    draft_config = payload.get("draft_config", {})
    session_state = payload.get("session_state", {})
    user_input = payload.get("user_input", "")

    if not user_input:
        raise HTTPException(status_code=400, detail="Missing user_input")

    info = draft_config.get("info", {})
    prompts = draft_config.get("prompts", {})

    name = info.get("name")
    description = info.get("description")
    dos = prompts.get("do", [])
    donts = prompts.get("don't", [])

    if not name or not description or not dos or not donts:
        missing = []
        if not name: missing.append("Name")
        if not description: missing.append("Description")
        if not dos: missing.append("Do's")
        if not donts: missing.append("Don'ts")
        raise HTTPException(
            status_code=422,
            detail=f"Validation failed: Missing required fields: {', '.join(missing)}"
        )

    context = prompts.get("context", {})
    for field in ["setting", "personality", "background", "role"]:
        if not context.get(field):
            context[field] = "chat with the user"
    prompts["context"] = context

    active_node_id = session_state.get("active_node_id")
    history = session_state.get("history", [])
    active_flow_id = session_state.get("active_flow_id", "main")
    open_topics = session_state.get("open_topics", [])
    bridge_turns = int(session_state.get("bridge_turns", 0) or 0)
    seen_chunk_counts = session_state.get("seen_chunk_counts", {}) or {}
    last_rag_mode = session_state.get("last_rag_mode")
    optional_last_turn_by_node = session_state.get("optional_last_turn_by_node", {}) or {}
    optional_last_any_turn = session_state.get("optional_last_any_turn")
    optional_global_blocked_until = session_state.get("optional_global_blocked_until")
    # Loop/cycle counters must survive between turns, otherwise a cycle never reaches its loop_count.
    raw_loop_state = session_state.get("loop_state") or {}
    loop_state = {
        "counters": dict(raw_loop_state.get("counters") or {}),
        "active_loop_id": raw_loop_state.get("active_loop_id"),
    }

    try:
        from scripts.core.session_manager import ChatSession
        from scripts.core.orchestrator import run_dialogue_pipeline
        session_inst = ChatSession(
            current_node_id=active_node_id,
            history=history,
            active_flow_id=active_flow_id,
            open_topics=open_topics,
            last_retrieved_chunks=session_state.get("last_retrieved_chunks", []) or [],
            bridge_turns=bridge_turns,
            seen_chunk_counts=seen_chunk_counts,
            last_rag_mode=last_rag_mode,
            optional_last_turn_by_node=optional_last_turn_by_node,
            optional_last_any_turn=optional_last_any_turn,
            optional_global_blocked_until=optional_global_blocked_until
        )
        pipeline_result = run_dialogue_pipeline(
            user_input=user_input,
            active_node_id=active_node_id,
            history=history,
            character_config=draft_config,
            loop_state=loop_state,
            session_instance=session_inst
        )

        response_text = ""
        for chunk in pipeline_result["response_stream"]:
            response_text += chunk

        char_name = info.get("name") or info.get("id") or "character"
        rag_settings = info.get("rag", {})
        pov_val = rag_settings.get("pov")
        if is_empty_pov(pov_val):
            pov_val = None

        chunks_formatted = []
        for rc in pipeline_result.get("retrieved_chunks", []):
            cid, ctext = extract_chunk_id_and_text(rc)
            chunks_formatted.append({"id": cid, "text": ctext})

        step_val = pipeline_result.get("active_step") or active_node_id or "start"
        step_name = pipeline_result.get("active_step_name")
        if not step_name or step_name == step_val:
            var_nodes = prompts.get("var_prompt", [])
            matched = next((n for n in var_nodes if n.get("id") == step_val), None)
            step_name = (matched.get("displayName") or matched.get("label") or step_val) if matched else step_val

        debug_payload = {
            "character": char_name,
            "step": step_val,
            "step_name": step_name,
            "pov": pov_val,
            "chunks": chunks_formatted,
            "active_flow_id": pipeline_result.get("active_flow_id", "main"),
            "open_topics": pipeline_result.get("open_topics", []),
            "intent": pipeline_result.get("intent", "resume_current_flow"),
            "dynamic_tools": pipeline_result.get("dynamic_tools", []),
            "rag_scheme": pipeline_result.get("rag_scheme"),
            "rag_ext_info": pipeline_result.get("rag_ext_info", "disabled"),
            "rag_filters": pipeline_result.get("rag_filters", {}),
            "rag_search_query": pipeline_result.get("rag_search_query", ""),
            "system_prompt": pipeline_result.get("system_prompt", ""),
            "user_payload": pipeline_result.get("user_payload", ""),
            "bridge_turns": pipeline_result.get("bridge_turns", 0),
            "bridge_redirected": pipeline_result.get("bridge_redirected", False),
            "seen_chunk_counts": pipeline_result.get("seen_chunk_counts", {}),
            "last_rag_mode": pipeline_result.get("last_rag_mode"),
            "optional_prompt": pipeline_result.get("optional_prompt")
        }

        return {
            "status": "success",
            "text": response_text,
            "next_node_id": pipeline_result["next_node_id"],
            "retrieved_chunks": pipeline_result["retrieved_chunks"],
            "last_retrieved_chunks": pipeline_result.get("last_retrieved_chunks", []),
            "metadata_categories": pipeline_result["metadata_categories"],
            "character": char_name,
            "step": step_val,
            "step_name": step_name,
            "pov": pov_val,
            "chunks": chunks_formatted,
            "bridge_turns": pipeline_result.get("bridge_turns", 0),
            "bridge_redirected": pipeline_result.get("bridge_redirected", False),
            "seen_chunk_counts": pipeline_result.get("seen_chunk_counts", {}),
            "last_rag_mode": pipeline_result.get("last_rag_mode"),
            "optional_last_turn_by_node": pipeline_result.get("optional_last_turn_by_node", {}),
            "optional_last_any_turn": pipeline_result.get("optional_last_any_turn"),
            "optional_global_blocked_until": pipeline_result.get("optional_global_blocked_until"),
            "optional_prompt": pipeline_result.get("optional_prompt"),
            "loop_state": loop_state,
            "warnings": pipeline_result.get("rag_errors", []),
            "debug": debug_payload
        }
    except LLMServiceError as e:
        raise HTTPException(
            status_code=503,
            detail=format_error_for_client(
                f"LLM error: {e}",
                "The AI response generator is not working right now. Please contact the developer."
            )
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=format_error_for_client(
                f"Pipeline execution failed: {str(e)}",
                "Something went wrong while generating a response. Please contact the developer."
            )
        )

@router.get("/test-serialization")
async def test_serialization():
    mock_id = "mock_character"
    mock_dir = os.path.join(CHARACTERS_DIR, mock_id)
    example_dir = os.path.join(CHARACTERS_DIR, "example")

    if os.path.exists(mock_dir):
        shutil.rmtree(mock_dir)

    try:
        shutil.copytree(example_dir, mock_dir)

        yaml = get_yaml_parser()
        prompts_file = os.path.join(mock_dir, "prompts.yaml")

        with open(prompts_file, "r", encoding="utf-8") as f:
            data = yaml.load(f)

        data["base_prompt"] = "Line 1 of updated prompt.\nLine 2 of updated prompt.\n"
        data["do"].append("Follow new instructions.")

        with open(prompts_file, "w", encoding="utf-8") as f:
            yaml.dump(data, f)

        with open(prompts_file, "r", encoding="utf-8") as f:
            updated_content = f.read()

        has_literal_marker = "base_prompt: |" in updated_content

        return {
            "status": "success",
            "has_literal_marker": has_literal_marker,
            "raw_content": updated_content
        }
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"status": "error", "detail": f"Serialization check failed: {str(e)}"}
        )