"""Load and save the application configuration."""

import json
import os
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "bookvoice"
CONFIG_PATH = CONFIG_DIR / "config.json"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "bookvoice"

DEFAULTS = {
    "tts_url": "http://127.0.0.1:8000",
    "llm": {
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
    },
    "prefetch_segments": 8,
    "max_inflight": 2,
    "audio_temperature": 0.85,
    "cache_cap_mb": 32768,
    "line_gap": 0.0,
    "idle_prerender": True,
    "idle_block_process_regex": "tf_linux64|tf_win64|hl2_linux",
    "mic_sink": "ponybook_sink",
    "narrator_voice_id": 31,
    "default_voice_id": 31,
    "library_dir": None,
    "recent_books": [],
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            out[k] = _merge(base[k], v)
        else:
            out[k] = v
    return out


def load() -> dict:
    try:
        user = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        user = {}
    return _merge(DEFAULTS, user)


def save(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    tmp.replace(CONFIG_PATH)


def library_dir(cfg: dict) -> Path:
    d = Path(cfg["library_dir"]) if cfg.get("library_dir") else DATA_DIR / "library"
    d.mkdir(parents=True, exist_ok=True)
    return d
