"""Tool schemas exposed to the model + dispatcher."""
from __future__ import annotations

from tools.creative import inspect_creative

_obj = lambda props, req=(): {"type": "object", "properties": props, "required": list(req)}  # noqa: E731

TOOLS = [
    {"type": "function", "function": {"name": "get_campaign_brief", "description": "Client goal, audience, qualifying outcome, budget and deadline for this case's campaign.", "parameters": _obj({})}},
    {"type": "function", "function": {"name": "get_case_overview", "description": "Scopes (eligibility, spend caps), every campaign ad x scope pair with spend, qualifying outcomes, primary metric, secondary metric and limit check, ad limits, ineligible deliveries, and a deterministic baseline plan. All data is already cut off at as_of.", "parameters": _obj({})}},
    {"type": "function", "function": {"name": "get_comparisons", "description": "Completed A/B comparisons reported by as_of, with both arms' spend, outcomes, secondary counts and limit check.", "parameters": _obj({})}},
    {"type": "function", "function": {"name": "get_peer_benchmarks", "description": "Peer/competitor deliveries for this campaign with comparability flags. Benchmark only if goal, audience and window are comparable.", "parameters": _obj({})}},
    {"type": "function", "function": {"name": "inspect_creative", "description": "Ad copy, CTA, and a description of the image or timestamped video frames, plus video segment engagement. Use when a creative detail could change what you fund or test.", "parameters": _obj({"ad_id": {"type": "string"}}, ["ad_id"])}},
    {"type": "function", "function": {"name": "get_video_segments", "description": "Playback retention and CTA clicks by timestamp range for an ad's video deliveries (timestamps are from the start of the original video).", "parameters": _obj({"ad_id": {"type": "string"}}, ["ad_id"])}},
    {"type": "function", "function": {"name": "compute_net_value", "description": "For net_value objectives: pass signed contribution per qualifying unit by ad_id (from the question). Returns net value = outcomes*value - settled spend per pair.", "parameters": _obj({"value_per_outcome_usd": {"type": "object", "additionalProperties": {"type": "number"}}}, ["value_per_outcome_usd"])}},
    {"type": "function", "function": {"name": "calc", "description": "Safe arithmetic (e.g. '2*38+25') and/or date addition for test cost and timing estimates.", "parameters": _obj({"expression": {"type": "string"}, "date_add": _obj({"date": {"type": "string"}, "days": {"type": "integer"}})})}},
    {"type": "function", "function": {"name": "submit_plan", "description": "Submit the final plan. Returns validation errors to fix, or accepted.", "parameters": _obj({
        "allocations": {"type": "array", "items": _obj({"ad_variant_id": {"type": "string"}, "scope_id": {"type": "string"}, "allocation_usd": {"type": "number"}}, ["ad_variant_id", "scope_id", "allocation_usd"])},
        "creative_recommendations": {"type": "array", "items": _obj({"ad_variant_id": {"type": ["string", "null"]}, "element": {"type": "string"}, "proposed_change": {"type": "string"}, "reference": {"type": ["string", "null"]}}, ["element", "proposed_change"])},
        "comparisons": {"type": "array", "items": {"type": "object", "properties": {"status": {"enum": ["analyzed", "proposed"]}, "comparison_id": {"type": ["string", "null"]}, "arms": {"type": "array", "items": {"type": "string"}}, "varied": {"type": "array", "items": {"type": "string"}}, "held_fixed": {"type": "array", "items": {"type": "string"}}, "finding": {"type": "string"}, "decision_rule": {"type": "string"}, "estimated_cost_usd": {"type": "object"}, "fits_budget": {"type": "boolean"}, "fits_deadline": {"type": "boolean"}, "timing_notes": {"type": "string"}}, "required": ["status", "arms", "varied", "held_fixed"]}},
        "evidence_refs": {"type": "array", "items": _obj({"source_id": {"type": "string"}, "detail": {"type": "string"}}, ["source_id", "detail"])},
        "net_value_terms": {"type": "object", "additionalProperties": {"type": "number"}},
        "rationale": {"type": "string"}}, ["allocations", "rationale"])}},
]


def dispatch(ctx, client, name: str, args: dict):
    if name == "get_campaign_brief":
        return ctx.brief()
    if name == "get_case_overview":
        return ctx.overview()
    if name == "get_comparisons":
        return ctx.comparisons()
    if name == "get_peer_benchmarks":
        return ctx.peers()
    if name == "inspect_creative":
        return inspect_creative(ctx, client, args.get("ad_id", ""))
    if name == "get_video_segments":
        return ctx.video_segments(args.get("ad_id", ""))
    if name == "compute_net_value":
        return ctx.net_value(args.get("value_per_outcome_usd") or {})
    if name == "calc":
        return ctx.calc(args.get("expression"), args.get("date_add"))
    return {"error": f"unknown tool {name}"}
