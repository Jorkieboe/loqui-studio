import os
import json
import urllib.request
from typing import Dict, Any, List
from dotenv import load_dotenv
import tiktoken
import httpx
from openai import OpenAI
from scripts.utils.config import CONFIG_PATH, load_config
from scripts.utils.logger import PipelineLogger

load_dotenv()

class LLMServiceError(RuntimeError):
    pass

_openai_client: OpenAI = None

def _get_openai_client(api_key: str) -> OpenAI:
    global _openai_client
    if _openai_client is None:
        # trust_env=False skips httpx's system proxy auto-detection, which on this
        # machine adds ~12-40s per request even though no proxy is configured.
        _openai_client = OpenAI(api_key=api_key, base_url=None, http_client=httpx.Client(trust_env=False))
    return _openai_client

def _is_preset_value_set(value: Any) -> bool:
    if value is None or value == "" or (isinstance(value, (list, dict)) and len(value) == 0):
        return False
    return True

def load_preset_config(preset_name: str = "default") -> Dict[str, Any]:
    if os.path.exists(CONFIG_PATH):
        try:
            config = load_config()
            return config.get("llm_presets", {}).get(preset_name, {})
        except Exception as e:
            PipelineLogger.error("Failed to load llm_presets config", e)
    return {
        "model": "gpt-4o-mini",
        "temperature": 0.7,
        "max_tokens": 1000,
        "presence_penalty": 0.0,
        "frequency_penalty": 0.0,
        "stop": None,
    }

_tiktoken_encoders: Dict[str, Any] = {}

def _get_encoder(model: str):
    if model not in _tiktoken_encoders:
        try:
            _tiktoken_encoders[model] = tiktoken.encoding_for_model(model)
        except Exception:
            try:
                _tiktoken_encoders[model] = tiktoken.get_encoding("cl100k_base")
            except Exception:
                _tiktoken_encoders[model] = None
    return _tiktoken_encoders[model]

def count_tokens(text: str, model: str = "gpt-4o-mini") -> int:
    encoding = _get_encoder(model)
    if encoding is None:
        return len(text) // 4
    return len(encoding.encode(text))

def api_request(
    messages: List[Dict[str, str]],
    preset_name: str = "default",
    stream: bool = True
) -> Any:
    preset = load_preset_config(preset_name)
    api_key = os.environ.get("OPENAI_API_KEY")
    model_name = preset.get("model") or "gpt-4o-mini"
    input_text = "".join([m.get("content", "") for m in messages])
    input_tokens = count_tokens(input_text, model_name)
    PipelineLogger.llm_status(f"Input token count calculated: {input_tokens}")
    from scripts.services.ollama_service import is_ollama_available, load_ollama_config
    ollama_cfg = load_ollama_config()
    ollama_active = ollama_cfg.get("llm_enabled", True) and is_ollama_available()
    if ollama_active:
        host = ollama_cfg.get("host", "http://127.0.0.1:11434").rstrip("/")
        model_name = ollama_cfg.get("llm_model", "llama3")
        PipelineLogger.llm_status(f"Routing request to Ollama native chat API: {model_name} at {host}")
        url = f"{host}/api/chat"
        options = {}
        ollama_param_map = {
            "temperature": "temperature",
            "max_tokens": "num_predict",
            "presence_penalty": "presence_penalty",
            "frequency_penalty": "frequency_penalty",
            "stop": "stop",
        }
        for preset_key, ollama_key in ollama_param_map.items():
            val = preset.get(preset_key)
            if _is_preset_value_set(val):
                options[ollama_key] = val
        payload = {
            "model": model_name,
            "messages": messages,
            "stream": stream,
        }
        if options:
            payload["options"] = options
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        try:
            if stream:
                response = urllib.request.urlopen(req, timeout=60)
                def response_generator():
                    try:
                        chunk_count = 0
                        full_content = ""
                        for line in response:
                            if line:
                                decoded_line = line.decode("utf-8").strip()
                                if decoded_line:
                                    try:
                                        chunk_data = json.loads(decoded_line)
                                    except Exception as parse_err:
                                        PipelineLogger.error("Ollama Parse Error", parse_err)
                                        raise LLMServiceError(f"Ollama response parse error: {parse_err}") from parse_err
                                    if chunk_data.get("error"):
                                        raise LLMServiceError(f"Ollama error: {chunk_data['error']}")
                                    delta = chunk_data.get("message", {}).get("content", "")
                                    chunk_count += 1
                                    if delta:
                                        full_content += delta
                                        yield delta
                        PipelineLogger.llm_output("", is_end=True)
                        PipelineLogger.llm_status(f"Ollama Stream completed. Total chunks: {chunk_count}")
                    finally:
                        response.close()
                return response_generator()
            else:
                with urllib.request.urlopen(req, timeout=60) as response:
                    res_data = json.loads(response.read().decode("utf-8"))
                    if res_data.get("error"):
                        raise LLMServiceError(f"Ollama error: {res_data['error']}")
                    content = res_data.get("message", {}).get("content", "")
                    PipelineLogger.llm_status(f"Ollama Non-stream response received. Length: {len(content) if content else 0}")
                    PipelineLogger.llm_output("", is_end=True)
                    return content
        except LLMServiceError:
            raise
        except Exception as e:
            PipelineLogger.error("Ollama Request failed", e)
            raise LLMServiceError(f"Ollama LLM request failed: {e}") from e
    if not api_key:
        msg = "No LLM provider configured: OPENAI_API_KEY is missing and Ollama LLM is not active."
        PipelineLogger.error(msg)
        raise LLMServiceError(msg)
    PipelineLogger.llm_status(f"Routing request to OpenAI/Cloud model: {model_name}")
    client = _get_openai_client(api_key)
    kwargs = {
        "model": model_name,
        "messages": messages,
        "stream": stream,
    }
    for key, val in preset.items():
        if key in ("model", "messages", "stream"):
            continue
        if _is_preset_value_set(val):
            kwargs[key] = val
    safe_kwargs = {k: v for k, v in kwargs.items() if k != "messages"}
    PipelineLogger.llm_status("Request parameters initialized", safe_kwargs)
    try:
        if stream:
            response = client.chat.completions.create(**kwargs)
            PipelineLogger.llm_status("Stream connection established. Streaming response:")
            def response_generator():
                chunk_count = 0
                full_content = ""
                try:
                    for chunk in response:
                        chunk_count += 1
                        if chunk.choices and len(chunk.choices) > 0:
                            delta = chunk.choices[0].delta.content
                            if delta is not None:
                                if delta:
                                    full_content += delta
                                    yield delta
                    PipelineLogger.llm_output(full_content)
                    PipelineLogger.llm_output("", is_end=True)
                    PipelineLogger.llm_status(f"Stream completed. Total chunks received: {chunk_count}")
                except Exception as stream_err:
                    PipelineLogger.error("API Stream failed", stream_err)
                    raise LLMServiceError(f"LLM stream failed: {stream_err}") from stream_err
            return response_generator()
        else:
            response = client.chat.completions.create(**kwargs)
            content = response.choices[0].message.content
            PipelineLogger.llm_status(f"Non-stream response received. Length: {len(content) if content else 0}")
            PipelineLogger.llm_output(content)
            PipelineLogger.llm_output("", is_end=True)
            return content
    except LLMServiceError:
        raise
    except Exception as e:
        PipelineLogger.error("API Request failed", e)
        raise LLMServiceError(f"LLM API request failed: {e}") from e