"""Central configuration. Override anything via environment variables or code/.env."""
from __future__ import annotations

import os
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
ROOT = CODE_DIR.parent
DATASET = ROOT / "dataset"
TRACE_DIR = CODE_DIR / "traces"
CACHE_DIR = CODE_DIR / "cache"
USAGE_LOG = CODE_DIR / "evaluation" / "usage_log.jsonl"
OUTPUT_CSV = ROOT / "output.csv"


def _load_dotenv() -> None:
    for p in (CODE_DIR / ".env", ROOT / ".env"):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.split(" #")[0].strip().strip('"').strip("'")
            os.environ.setdefault(k.strip(), v)


_load_dotenv()


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def env_bool(name: str, default: bool) -> bool:
    return env(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def env_list(name: str) -> list[str]:
    return [x.strip() for x in env(name).split(",") if x.strip()]


# ---- OpenRouter -----------------------------------------------------------
OPENROUTER_API_KEY = env("OPENROUTER_API_KEY")
OPENROUTER_BASE_URL = env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")

# MODEL: "auto" | one slug | comma list of slugs (tried in order, failing over on limits)
MODEL = env("MODEL", "auto")
# VISION_MODEL: "same" | "auto" | "off" | slug(s). Used only to describe images/video frames.
VISION_MODEL = env("VISION_MODEL", "same")

# --- how MODEL=auto builds its pool ---
AUTO_MODELS = env_list("AUTO_MODELS")           # explicit pool (priority order). Empty = discover from OpenRouter
AUTO_FREE_ONLY = env_bool("AUTO_FREE_ONLY", False)
AUTO_MAX_OUTPUT_PRICE_PER_M = float(env("AUTO_MAX_OUTPUT_PRICE_PER_M", "3.0"))  # USD / 1M output tokens
AUTO_MIN_CONTEXT = int(env("AUTO_MIN_CONTEXT", "32000"))
AUTO_POOL_SIZE = int(env("AUTO_POOL_SIZE", "8"))
AUTO_INCLUDE = env_list("AUTO_INCLUDE")         # substrings a slug must contain (any)
AUTO_EXCLUDE = env_list("AUTO_EXCLUDE")         # substrings to skip

# ---- agent behaviour ------------------------------------------------------
MAX_WORKERS = int(env("MAX_WORKERS", "4"))
MAX_TOOL_ROUNDS = int(env("MAX_TOOL_ROUNDS", "8"))
MAX_PLAN_ATTEMPTS = int(env("MAX_PLAN_ATTEMPTS", "3"))
TEMPERATURE = float(env("TEMPERATURE", "0.1"))
MAX_TOKENS = int(env("MAX_TOKENS", "4000"))
LLM_CALL_DEADLINE = int(env("LLM_CALL_DEADLINE", "300"))  # seconds before a case falls back
REQUEST_TIMEOUT = int(env("REQUEST_TIMEOUT", "120"))
USE_VISION = env_bool("USE_VISION", True)
VIDEO_FRAMES = int(env("VIDEO_FRAMES", "6"))
BACKEND = env("LLM_BACKEND", "openrouter")  # "mock" = offline smoke test, no API calls
