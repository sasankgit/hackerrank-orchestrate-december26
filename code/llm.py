"""OpenRouter client with a failover model pool (MODEL=auto) and usage logging."""
from __future__ import annotations

import json
import threading
import time

import requests

import config

_log_lock = threading.Lock()


class LLMUnavailable(RuntimeError):
    pass


def _log_usage(rec: dict) -> None:
    config.USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with _log_lock, open(config.USAGE_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def reset_usage_log() -> None:
    config.USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    config.USAGE_LOG.write_text("", encoding="utf-8")


def discover_models() -> list[dict]:
    """Fetch OpenRouter's model catalogue (cached 12h)."""
    cache = config.CACHE_DIR / "openrouter_models.json"
    config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if cache.exists() and time.time() - cache.stat().st_mtime < 12 * 3600:
        return json.loads(cache.read_text(encoding="utf-8"))
    r = requests.get(f"{config.OPENROUTER_BASE_URL}/models", timeout=30)
    r.raise_for_status()
    out = []
    for m in r.json().get("data", []):
        p = m.get("pricing") or {}
        try:
            pp, cp = float(p.get("prompt", 0)), float(p.get("completion", 0))
        except (TypeError, ValueError):
            continue
        if pp < 0 or cp < 0:  # router meta-models report -1
            continue
        out.append({
            "id": m["id"], "context": m.get("context_length") or 0,
            "prompt_price": pp, "completion_price": cp,
            "tools": "tools" in (m.get("supported_parameters") or []),
            "vision": "image" in ((m.get("architecture") or {}).get("input_modalities") or []),
        })
    cache.write_text(json.dumps(out), encoding="utf-8")
    return out


def _auto_pool(need_vision: bool) -> list[dict]:
    if config.AUTO_MODELS:
        return [{"id": i} for i in config.AUTO_MODELS]
    cands = []
    for m in discover_models():
        if not m["tools"] or m["context"] < config.AUTO_MIN_CONTEXT:
            continue
        if need_vision and not m["vision"]:
            continue
        free = m["completion_price"] == 0 and m["prompt_price"] == 0
        if config.AUTO_FREE_ONLY and not free:
            continue
        if m["completion_price"] * 1e6 > config.AUTO_MAX_OUTPUT_PRICE_PER_M:
            continue
        if config.AUTO_INCLUDE and not any(s in m["id"] for s in config.AUTO_INCLUDE):
            continue
        if any(s in m["id"] for s in config.AUTO_EXCLUDE):
            continue
        cands.append(m)
    # quality proxy: pricier (within cap) first, then larger context
    cands.sort(key=lambda m: (-m["completion_price"], -m["context"]))
    return cands[: config.AUTO_POOL_SIZE]


class Pool:
    """Priority-ordered models; a model that hits a limit is parked and the next one is used."""

    def __init__(self, spec: str, need_vision: bool = False):
        self.spec, self.need_vision = spec.strip(), need_vision
        self.lock = threading.Lock()
        self.cool: dict[str, float] = {}
        self.dead: set[str] = set()
        self._models: list[dict] | None = None

    def models(self) -> list[dict]:
        with self.lock:
            if self._models is None:
                s = self.spec.lower()
                if s == "off":
                    self._models = []
                elif s == "auto":
                    self._models = _auto_pool(self.need_vision)
                else:
                    self._models = [{"id": x.strip()} for x in self.spec.split(",") if x.strip()]
            return self._models

    def pick(self, deadline: float) -> dict:
        ms = self.models()
        if not ms:
            raise LLMUnavailable(f"no models available for spec '{self.spec}'")
        while True:
            with self.lock:
                live = [m for m in ms if m["id"] not in self.dead]
                if not live:
                    raise LLMUnavailable("every model in the pool was rejected")
                now = time.time()
                for m in live:
                    if self.cool.get(m["id"], 0) <= now:
                        return m
                wait = min(self.cool[m["id"]] for m in live) - now
            if time.time() + wait > deadline:
                raise LLMUnavailable("all models are rate limited")
            time.sleep(min(max(wait, 0.5), 15))

    def park(self, mid: str, seconds: float) -> None:
        with self.lock:
            self.cool[mid] = time.time() + seconds

    def kill(self, mid: str) -> None:
        with self.lock:
            self.dead.add(mid)


class _Retry(Exception):
    def __init__(self, seconds: float, kill: bool = False, why: str = ""):
        self.seconds, self.kill, self.why = seconds, kill, why


class Client:
    def __init__(self):
        self.text = Pool(config.MODEL)
        vspec = config.MODEL if config.VISION_MODEL == "same" else config.VISION_MODEL
        self.vision = Pool(vspec, need_vision=True)
        if not config.OPENROUTER_API_KEY:
            raise LLMUnavailable("OPENROUTER_API_KEY is not set (see code/.env.example)")

    def _post(self, model: dict, payload: dict) -> dict:
        h = {"Authorization": f"Bearer {config.OPENROUTER_API_KEY}", "Content-Type": "application/json",
             "X-Title": "orchestrate-campaign-agent"}
        try:
            r = requests.post(f"{config.OPENROUTER_BASE_URL}/chat/completions", headers=h,
                              json={**payload, "model": model["id"]}, timeout=config.REQUEST_TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as e:
            raise _Retry(10, why=type(e).__name__)
        code = r.status_code
        try:
            body = r.json()
        except ValueError:
            raise _Retry(10, why=f"non-json {code}")
        err = body.get("error") if isinstance(body, dict) else None
        if err:
            code = int(err.get("code") or code) if str(err.get("code", code)).isdigit() else code
        if code == 401:
            raise LLMUnavailable("OpenRouter rejected the API key (401)")
        if code == 429:
            ra = r.headers.get("Retry-After")
            raise _Retry(float(ra) if ra and ra.isdigit() else 30, why="rate limited")
        if code == 402:
            raise _Retry(600, why="credits/limit exhausted for this model")
        if code in (400, 404):
            msg = json.dumps(err or body)[:300].lower()
            if any(w in msg for w in ("tool", "endpoint", "support", "modalit", "image", "no allowed providers")):
                raise _Retry(0, kill=True, why=f"unsupported: {msg[:120]}")
            raise LLMUnavailable(f"bad request: {msg}")
        if code >= 500 or code == 408 or err:
            raise _Retry(15, why=f"server {code}")
        if not body.get("choices"):
            raise _Retry(15, why="empty choices")
        return body

    def chat(self, messages: list[dict], tools: list[dict] | None = None, kind: str = "text",
             max_tokens: int | None = None, case_id: str | None = None) -> dict:
        pool = self.text if kind == "text" else self.vision
        deadline = time.time() + config.LLM_CALL_DEADLINE
        payload: dict = {"messages": messages, "temperature": config.TEMPERATURE,
                         "max_tokens": max_tokens or config.MAX_TOKENS, "usage": {"include": True}}
        if tools:
            payload.update(tools=tools, tool_choice="auto", provider={"require_parameters": True})
        notes = []
        while time.time() < deadline:
            m = pool.pick(deadline)
            t0 = time.time()
            try:
                body = self._post(m, payload)
            except _Retry as e:
                notes.append(f"{m['id']}: {e.why}")
                pool.kill(m["id"]) if e.kill else pool.park(m["id"], e.seconds)
                continue
            u = body.get("usage") or {}
            cost = u.get("cost")
            if cost is None and "prompt_price" in m:
                cost = u.get("prompt_tokens", 0) * m["prompt_price"] + u.get("completion_tokens", 0) * m["completion_price"]
            _log_usage({"ts": time.time(), "case_id": case_id, "kind": kind, "model": m["id"],
                        "provider": body.get("provider"), "prompt_tokens": u.get("prompt_tokens", 0),
                        "completion_tokens": u.get("completion_tokens", 0), "cost_usd": cost or 0.0,
                        "latency_s": round(time.time() - t0, 2)})
            ch = body["choices"][0]
            return {"message": ch["message"], "model": m["id"], "usage": u, "finish_reason": ch.get("finish_reason")}
        raise LLMUnavailable("deadline exceeded; " + "; ".join(notes[-3:]))


def make_client():
    if config.BACKEND == "mock":
        from tests.mock_llm import MockClient
        return MockClient()
    return Client()
