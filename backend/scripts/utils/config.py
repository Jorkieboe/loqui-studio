import os
import json
from dotenv import load_dotenv

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(BACKEND_DIR, "config.json")
ASSETS_DIR = os.path.join(BACKEND_DIR, "assets")
CHARACTERS_DIR = os.path.join(ASSETS_DIR, "characters")
RAG_SCHEMES_DIR = os.path.join(ASSETS_DIR, "rag_schemes")

_config_cache: dict = {}
_config_cache_mtime: float = -1.0

def load_config() -> dict:
    """Returns a cached parse of config.json, re-read only when its mtime changes.
    Treat the returned dict as read-only — callers share this same object."""
    global _config_cache, _config_cache_mtime
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        mtime = -1.0
    if not _config_cache or mtime != _config_cache_mtime:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            _config_cache = json.load(f)
        _config_cache_mtime = mtime
    return _config_cache

def load_project_env() -> None:
    load_dotenv()
    load_dotenv(os.path.join(BACKEND_DIR, "..", ".env"))
    load_dotenv(os.path.join(BACKEND_DIR, ".env"))

def is_dev_mode() -> bool:
    env_val = os.environ.get("DEV_MODE")
    if env_val is not None:
        return env_val.strip().lower() in ("1", "true", "yes", "on")
    if os.path.exists(CONFIG_PATH):
        try:
            cfg = load_config()
            if "dev_mode" in cfg:
                return bool(cfg["dev_mode"])
        except Exception:
            pass
    return False

def format_error_for_client(detailed_message: str, generic_message: str) -> str:
    if is_dev_mode():
        return detailed_message
    return generic_message