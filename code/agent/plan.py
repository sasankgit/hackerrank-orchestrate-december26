"""Deterministic validation of a model-proposed plan, and assembly of the final CSV row.
Numbers in decision_metrics / evidence come from the tools, never from model text."""
from __future__ import annotations

import json
from collections import defaultdict

from tools.context import CaseContext, num

COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def validate(plan: dict, ctx: CaseContext) -> tuple[list[str], list[str]]:
    errs, warns = [], []
    pairs = {(p["ad_id"], p["scope_id"]): p for p in ctx.pairs()}
    used, total, seen = defaultdict(float), 0.0, set()
    for a in plan.get("allocations") or []:
        key = (a.get("ad_variant_id"), a.get("scope_id"))
        amt = a.get("allocation_usd")
        if not isinstance(amt, (int, float)) or amt <= 0:
            errs.append(f"{key}: allocation_usd must be > 0")
            continue
        if key in seen:
            errs.append(f"{key}: duplicate allocation, merge it")
        seen.add(key)
        p = pairs.get(key)
        if p is None:
            errs.append(f"{key}: not a campaign ad x scope pair for this case (see fundable_pairs)")
            continue
        if not p["eligible_scope"]:
            errs.append(f"{key}: scope is not eligible")
            continue
        if amt > (p["fundable_cap_usd"] or 0) + 1e-9:
            errs.append(f"{key}: ${amt} exceeds cap ${p['fundable_cap_usd']} (scope cap and ad limit)")
        if p["secondary"]["meets_limit"] is not True:
            errs.append(f"{key}: secondary limit not established as met (status={p['secondary']['status']}, meets_limit={p['secondary']['meets_limit']}); leave unallocated")
        if p["outcome"]["status"] != "confirmed" or not p["outcome"]["count"]:
            errs.append(f"{key}: no confirmed qualifying outcomes; unsupported")
        elif ctx.min_outcomes and p["outcome"]["count"] < ctx.min_outcomes:
            errs.append(f"{key}: only {p['outcome']['count']} confirmed outcomes, request requires at least {ctx.min_outcomes}")
        used[key[1]] += amt
        total += amt
    for sid, u in used.items():
        cap = ctx.scope_cap(ctx.d.scopes[sid])
        if u > cap + 1e-9:
            errs.append(f"scope {sid}: total ${u} exceeds scope cap ${cap}")
    if total > ctx.budget + 1e-9:
        errs.append(f"total allocation ${total} exceeds budget ${ctx.budget}")
    if not (plan.get("rationale") or "").strip():
        errs.append("rationale is empty")
    if not plan.get("allocations"):
        warns.append("no allocations: whole budget unallocated")
    return errs, warns


def _sum_costs(c: dict) -> float | None:
    if not isinstance(c, dict):
        return None
    for k in ("total", "total_usd", "total_cost_usd"):
        if isinstance(c.get(k), (int, float)):
            return float(c[k])
    vals = [v for v in c.values() if isinstance(v, (int, float))]
    return float(sum(vals)) if vals else None


def assemble(plan: dict, ctx: CaseContext) -> tuple[dict, list[str]]:
    notes = []
    allocs = [{"ad_variant_id": a["ad_variant_id"], "scope": {"scope_id": a["scope_id"]}, "allocation_usd": num(a["allocation_usd"])}
              for a in plan.get("allocations") or []]
    spent = sum(a["allocation_usd"] for a in allocs)
    unalloc = round(ctx.budget - spent, 2)

    terms = plan.get("net_value_terms") or {}
    funded = [(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocs]
    pairs = {(p["ad_id"], p["scope_id"]): p for p in ctx.pairs()}
    order = funded + [k for k, p in sorted(pairs.items(), key=lambda kv: (kv[1]["primary"]["value"] is None, kv[1]["primary"]["value"] or 0))
                      if k not in funded and p["eligible_scope"]]
    metrics = []
    for k in order[:12]:
        p = pairs.get(k)
        if not p:
            continue
        prim = dict(p["primary"])
        if ctx.req["objective"] == "net_value" and p["ad_id"] in terms and p["outcome"]["count"] is not None:
            prim = {"name": "net_value", "value": num(p["outcome"]["count"] * terms[p["ad_id"]] - p["settled_spend_usd"]), "unit": "USD", "status": p["outcome"]["status"]}
        elif ctx.req["objective"] == "max_confirmed_outcomes":
            prim = {"name": "confirmed_outcomes", "value": p["outcome"]["count"], "unit": "count", "status": p["outcome"]["status"]}
        s = p["secondary"]
        metrics.append({"ad_variant_id": p["ad_id"], "scope": {"scope_id": p["scope_id"]}, "spend_usd": p["spend_usd"],
                        "qualifying_outcomes": p["outcome"]["count"], "primary": prim,
                        "secondary": {"name": s["name"], "value": s["value"], "unit": "percent", "status": s["status"],
                                      "limit": s["limit"], "operator": s["operator"], "meets_limit": s["meets_limit"]}})

    # comparisons
    comps_ctx = {c["comparison_id"]: c for c in ctx.comparisons()["completed_comparisons"]}
    comps = []
    for c in plan.get("comparisons") or []:
        c = {k: v for k, v in c.items() if v is not None or k == "comparison_id"}
        if c.get("status") == "analyzed":
            cid = c.get("comparison_id")
            if cid not in comps_ctx:
                notes.append(f"dropped analyzed comparison {cid}: not visible at as_of")
                continue
            c["arm_results"] = {a: {k: v[k] for k in ("delivery_ids", "spend_usd", "outcomes", "cost_per_outcome", "secondary_numerator", "secondary_denominator", "secondary_value_pct", "meets_limit")}
                                for a, v in comps_ctx[cid]["arms"].items()}
        else:
            c["status"], c["comparison_id"] = "proposed", None
            cost = _sum_costs(c.get("estimated_cost_usd"))
            if cost is not None:
                c["available_for_test_usd"] = unalloc
                c["fits_budget"] = cost <= unalloc + 1e-9
        comps.append(c)

    # evidence: deterministic refs for every pair shown + model-provided refs that were actually retrieved
    refs, have = [], set()

    def add(sid, detail):
        if sid and (sid, detail) not in have:
            have.add((sid, detail))
            refs.append({"source_id": sid, "detail": detail})

    add(ctx.case_id, f"Objective {ctx.req['objective']}; budget ${num(ctx.budget)}; evidence cutoff {ctx.as_of}.")
    for k in order[:12]:
        p = pairs.get(k)
        if not p:
            continue
        add(p["scope_id"], f"{p['region']} placement; spend cap ${p['scope_cap_usd']}.")
        if p["ad_limit"]:
            add(p["ad_limit"]["limit_id"], f"Ad limit for {p['ad_id']} in {p['scope_id']}: {p['ad_limit']['reason']}")
        o, s = p["outcome"], p["secondary"]
        for rid in o["report_ids"]:
            add(rid, f"{p['region']} qualifying outcome report for {p['ad_id']}: " + (f"{o['count']} outcomes." if o["count"] is not None else f"pending, expected {o['settles_on']}."))
        for rid in s["report_ids"]:
            add(rid, f"{s['name']} for {p['ad_id']}: " + (f"{s['numerator']} of {s['denominator']} over {s['window_days']} days." if s["numerator"] is not None else f"pending, expected {s['settles_on']}."))
    for r in plan.get("evidence_refs") or []:
        if r.get("source_id") in ctx.seen:
            add(r["source_id"], r.get("detail", ""))
        else:
            notes.append(f"dropped evidence ref {r.get('source_id')}: never retrieved")

    row = {"case_id": ctx.case_id, "allocations_json": allocs, "unallocated_budget_usd": num(unalloc),
           "decision_metrics_json": metrics, "creative_recommendations_json": [
               {"ad_variant_id": c.get("ad_variant_id"), "element": c.get("element"), "proposed_change": c.get("proposed_change"),
                "reference": c.get("reference")} for c in plan.get("creative_recommendations") or []],
           "comparisons_json": comps, "evidence_refs_json": refs, "rationale": " ".join((plan.get("rationale") or "").split())}
    return row, notes


def to_csv_row(row: dict) -> dict:
    out = {}
    for c in COLUMNS:
        v = row[c]
        out[c] = json.dumps(v, separators=(",", ":"), ensure_ascii=False) if c.endswith("_json") else ("" if v is None else v)
    return out


def baseline_to_plan(ctx: CaseContext, reason: str) -> dict:
    b = ctx.baseline_plan()
    n = len(b["allocations"])
    return {"allocations": b["allocations"], "creative_recommendations": [], "comparisons": [], "evidence_refs": [],
            "rationale": (f"Deterministic plan ({reason}): funds {n} eligible placement(s) ranked by cost per confirmed outcome, "
                          f"each with a confirmed secondary result inside the {ctx.sec_op}{num(ctx.sec_limit)}% limit and within scope and ad caps; "
                          f"${num(ctx.budget - sum(a['allocation_usd'] for a in b['allocations']))} stays unallocated because the remaining options are pending, over the limit, ineligible or capped. "
                          f"Evidence is cut off at {ctx.as_of}.")}
