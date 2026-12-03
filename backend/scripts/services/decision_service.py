import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Union

from scripts.utils.config import CONFIG_PATH, load_config, load_project_env
from scripts.utils.logger import PipelineLogger

load_project_env()

class DecisionServiceError(RuntimeError):
    pass

def load_jev_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "api_url": "https://api.typesafe.ai/v1/systemone",
        "model": "jev-latest",
        "state_key": "state",
        "schema_key": "questions",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "timeout": 15,
    }
    if os.path.exists(CONFIG_PATH):
        try:
            data = load_config()
            if isinstance(data.get("jev"), dict):
                cfg.update(data["jev"])
        except Exception as e:
            PipelineLogger.error("Failed to load jev config from config.json", e)

    env_url = os.environ.get("JEV_API_URL")
    if env_url:
        cfg["api_url"] = env_url
    env_model = os.environ.get("JEV_MODEL")
    if env_model:
        cfg["model"] = env_model
    env_state_key = os.environ.get("JEV_STATE_KEY")
    if env_state_key:
        cfg["state_key"] = env_state_key
    env_schema_key = os.environ.get("JEV_SCHEMA_KEY")
    if env_schema_key is not None:
        cfg["schema_key"] = env_schema_key
    return cfg

def call_jev(
    state: str,
    questions: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
) -> Any:
    jev_cfg = cfg if cfg is not None else load_jev_config()
    resolved_key = (api_key if api_key is not None else os.environ.get("JEV_API_KEY", "")).strip()
    if not resolved_key:
        raise DecisionServiceError("JEV_API_KEY is missing")

    api_url = (jev_cfg.get("api_url") or "").strip()
    if not api_url:
        raise DecisionServiceError("JEV_API_URL (or config.json jev.api_url) is not configured")

    model = jev_cfg.get("model", "jev-latest")
    state_key = jev_cfg.get("state_key", "state")
    schema_key = jev_cfg.get("schema_key", "questions")
    auth_header = jev_cfg.get("auth_header", "Authorization")
    auth_prefix = jev_cfg.get("auth_prefix", "Bearer ")
    timeout = int(jev_cfg.get("timeout", 15))

    if schema_key:
        payload = {"model": model, state_key: state, schema_key: questions}
    else:
        payload = {"model": model, state_key: state, **questions}

    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        auth_header: f"{auth_prefix}{resolved_key}",
    }
    req = urllib.request.Request(api_url, data=data, headers=headers, method="POST")

    PipelineLogger.llm_status(
        f"Jev API request -> url={api_url}, model={model}, questions={list(questions.keys())}"
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw_body = response.read().decode("utf-8")
            PipelineLogger.llm_status(f"Jev API raw response <- {raw_body}")
            return json.loads(raw_body)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8")
        except Exception:
            pass
        raise DecisionServiceError(f"Jev API HTTP {e.code}: {err_body or e.reason}") from e
    except DecisionServiceError:
        raise
    except Exception as e:
        raise DecisionServiceError(f"Jev API request failed: {e}") from e

def _normalize_evaluation_item(item: Any) -> Dict[str, Any]:
    if isinstance(item, str):
        return {"choice": item.strip(), "confidence": None}
    if isinstance(item, dict):
        choice = item.get("choice")
        if isinstance(choice, str):
            choice = choice.strip()
        confidence = item.get("confidence")
        if confidence is None:
            confidence = item.get("score")
        return {"choice": choice, "confidence": confidence}
    return {"choice": None, "confidence": None}

def _extract_question_answer(response_data: Any, question_key: str) -> Any:
    if isinstance(response_data, str):
        return response_data
    if not isinstance(response_data, dict):
        return None
    for container in (
        response_data,
        response_data.get("answers"),
        response_data.get("results"),
        response_data.get("result"),
        response_data.get("output"),
        response_data.get("data"),
    ):
        if isinstance(container, dict) and question_key in container and container[question_key] is not None:
            return container[question_key]
    if "choice" in response_data:
        return response_data
    return None

def parse_jev_evaluations(response_data: Any, question_key: str) -> List[Dict[str, Any]]:
    answer = _extract_question_answer(response_data, question_key)
    if answer is None:
        raw_keys = list(response_data.keys()) if isinstance(response_data, dict) else type(response_data).__name__
        PipelineLogger.error(
            f"Jev response missing question key '{question_key}'. Available keys/type: {raw_keys}"
        )
        return []
    if isinstance(answer, list):
        parsed = [_normalize_evaluation_item(item) for item in answer]
    elif isinstance(answer, dict) and isinstance(answer.get("choices"), list):
        parsed = [_normalize_evaluation_item(item) for item in answer["choices"]]
    else:
        parsed = [_normalize_evaluation_item(answer)]
    PipelineLogger.llm_status(f"Jev parsed evaluations for '{question_key}': {parsed}")
    return parsed

def _normalize_choices(choices: Union[Dict[str, str], List[str]]) -> Dict[str, str]:
    if isinstance(choices, dict):
        return {str(k): str(v) for k, v in choices.items()}
    if isinstance(choices, list):
        return {str(item): str(item) for item in choices if str(item).strip()}
    raise ValueError("choices must be a dict or list of strings")

def evaluate_decision(
    instruction: str,
    choices: Union[Dict[str, str], List[str]],
    message: str,
    question_key: str = "choice_1",
) -> List[Dict[str, Any]]:
    criteria = _normalize_choices(choices)
    if not criteria:
        raise ValueError("choices must not be empty")

    questions = {
        question_key: {
            "type": "choice",
            "instructions": instruction,
            "criteria": criteria,
        }
    }
    raw_response = call_jev(state=message, questions=questions)
    return parse_jev_evaluations(raw_response, question_key)

def evaluate_decisions(
    questions: Dict[str, Dict[str, Any]],
    message: str,
) -> Dict[str, List[Dict[str, Any]]]:
    if not questions:
        raise ValueError("questions must not be empty")

    normalized_questions: Dict[str, Dict[str, Any]] = {}
    for q_key, q_cfg in questions.items():
        criteria = _normalize_choices(q_cfg.get("criteria", {}))
        if not criteria:
            raise ValueError(f"choices for '{q_key}' must not be empty")
        normalized_questions[q_key] = {
            "type": q_cfg.get("type", "choice"),
            "instructions": q_cfg.get("instructions", ""),
            "criteria": criteria,
        }

    raw_response = call_jev(state=message, questions=normalized_questions)
    return {
        q_key: parse_jev_evaluations(raw_response, q_key)
        for q_key in normalized_questions
    }