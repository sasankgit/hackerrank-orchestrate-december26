"""Tool-calling agent loop for one request. Always returns a valid row (falls back to the deterministic plan)."""
from __future__ import annotations

import json
import time

import config
from agent.plan import assemble, baseline_to_plan, validate
from llm import LLMUnavailable
from tools.context import CaseContext
from tools.registry import TOOLS, dispatch

SYSTEM = (config.CODE_DIR / "prompts" / "system.md").read_text(encoding="utf-8")


def _trunc(obj, n=14000):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + f'..."[truncated {len(s) - n} chars in trace only]'


def _json_from_text(txt: str):
    s, e = (txt or "").find("{"), (txt or "").rfind("}")
    if s < 0:
        return None
    try:
        return json.loads(txt[s:e + 1])
    except ValueError:
        return None


def run_case(req: dict, client) -> dict:
    ctx = CaseContext(req)
    trace = {"case_id": ctx.case_id, "as_of": ctx.as_of, "events": [], "models": [], "mode": "llm", "fallback_reason": None,
             "plan_attempts": [], "started": time.time()}
    user = ("Request:\n" + json.dumps({k: v for k, v in req.items() if v != ""}, ensure_ascii=False))
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
    plan = None
    attempts = 0
    try:
        for _ in range(config.MAX_TOOL_ROUNDS + config.MAX_PLAN_ATTEMPTS):
            resp = client.chat(msgs, tools=TOOLS, kind="text", case_id=ctx.case_id)
            m = resp["message"]
            trace["models"].append(resp["model"])
            calls = m.get("tool_calls") or []
            msgs.append({"role": "assistant", "content": m.get("content") or "", **({"tool_calls": calls} if calls else {})})
            trace["events"].append({"type": "assistant", "model": resp["model"], "content": (m.get("content") or "")[:2000],
                                    "tool_calls": [{"name": c["function"]["name"], "arguments": c["function"]["arguments"][:3000]} for c in calls]})
            if not calls:
                guess = _json_from_text(m.get("content"))
                if guess and "allocations" in guess:
                    calls = [{"id": "text_plan", "function": {"name": "submit_plan", "arguments": json.dumps(guess)}}]
                    msgs.pop()
                else:
                    msgs.append({"role": "user", "content": "Use the tools, then call submit_plan with your final plan."})
                    continue
            done = False
            for c in calls:
                name = c["function"]["name"]
                try:
                    args = json.loads(c["function"]["arguments"] or "{}")
                except ValueError:
                    args = {}
                if name == "submit_plan":
                    attempts += 1
                    errs, warns = validate(args, ctx)
                    trace["plan_attempts"].append({"errors": errs, "warnings": warns})
                    if not errs or attempts >= config.MAX_PLAN_ATTEMPTS:
                        plan, done = (args if not errs else None), True
                        if errs:
                            trace["fallback_reason"] = "plan failed validation: " + "; ".join(errs)[:400]
                        result = {"accepted": not errs, "errors": errs, "warnings": warns}
                    else:
                        result = {"accepted": False, "errors": errs, "warnings": warns}
                else:
                    result = dispatch(ctx, client, name, args)
                trace["events"].append({"type": "tool", "name": name, "arguments": args if name != "submit_plan" else "(plan)", "result": _trunc(result)})
                if c["id"] != "text_plan":
                    msgs.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result, ensure_ascii=False, default=str)})
            if done:
                break
        else:
            trace["fallback_reason"] = "no accepted plan within the round limit"
    except LLMUnavailable as e:
        trace["fallback_reason"] = f"LLM unavailable: {e}"
    if plan is None:
        trace["mode"] = "fallback"
        plan = baseline_to_plan(ctx, trace["fallback_reason"] or "fallback")
    row, notes = assemble(plan, ctx)
    trace.update(row=row, assemble_notes=notes, retrieved_ids=sorted(ctx.seen), ended=time.time())
    return trace
