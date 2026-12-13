"""Offline stand-in for the LLM client (LLM_BACKEND=mock). It follows the baseline plan so the
whole pipeline (tools, validation, assembly, CSV, evaluator) can be exercised without an API key."""
from __future__ import annotations

import json


class MockClient:
    def chat(self, messages, tools=None, kind="text", max_tokens=None, case_id=None):
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        if not tool_msgs:
            calls = [{"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": "{}"}}
                     for i, n in enumerate(["get_campaign_brief", "get_case_overview", "get_comparisons"])]
            return {"message": {"content": "", "tool_calls": calls}, "model": "mock/offline", "usage": {}}
        overview = next((json.loads(m["content"]) for m in tool_msgs if '"baseline_plan"' in m["content"]), None)
        comps = next((json.loads(m["content"]) for m in tool_msgs if '"completed_comparisons"' in m["content"]), {})
        base = overview["baseline_plan"]["allocations"] if overview else []
        plan = {"allocations": base, "creative_recommendations": [],
                "comparisons": [{"status": "analyzed", "comparison_id": c["comparison_id"], "arms": list(c["arms"]), "varied": ["see arms"],
                                 "held_fixed": ["see arms"], "finding": "mock"} for c in comps.get("completed_comparisons", [])[:1]],
                "evidence_refs": [], "rationale": "Mock plan: funds baseline placements within caps and limits."}
        call = {"id": "s1", "type": "function", "function": {"name": "submit_plan", "arguments": json.dumps(plan)}}
        return {"message": {"content": "", "tool_calls": [call]}, "model": "mock/offline", "usage": {}}
