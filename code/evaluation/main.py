"""Whole-agent evaluator: evidence -> reasoning -> decision, one verdict per case.

  python3 code/evaluation/main.py [--output output.csv] [--traces code/traces] [--judge] [--sample]

Metrics are RE-DERIVED from the raw SQLite files with separate code (not the agent's tools), so a bug in the
agent's evidence layer cannot hide itself. Writes evaluation/evaluation.md and evaluation/usage_report.md.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config  # noqa: E402

DS = config.DATASET
JSON_COLS = ["allocations_json", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json"]
ID_TABLES = [("outcome-report_", "outcome_reports.sqlite", "outcome_reports", "report_id", "reported_on"),
             ("secondary-report_", "secondary_reports.sqlite", "secondary_reports", "report_id", "reported_on"),
             ("ad-limit_", "ad_limits.sqlite", "ad_limits", "limit_id", "reported_on"),
             ("video-segment_", "video_segment_metrics.sqlite", "video_segment_metrics", "segment_report_id", "reported_on"),
             ("delivery_", "delivery_report.sqlite", "delivery_report", "delivery_id", "delivery_date"),
             ("scope_", "case_scopes.sqlite", "case_scopes", "scope_id", None), ("ad_", "ads.sqlite", "ads", "ad_id", None)]


def q(db, sql, args=()):
    c = sqlite3.connect(f"file:{DS / db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def recompute(req, ad, scope):
    """Independent spend/outcome/secondary for one ad x scope at as_of."""
    ao = req["as_of"]
    dels = q("delivery_report.sqlite", "SELECT * FROM delivery_report WHERE ad_id=? AND scope_id=? AND delivery_date<=?", (ad, scope, ao))
    spend = outs = sn = sd = 0
    pending = False
    for d in dels:
        o = q("outcome_reports.sqlite", "SELECT * FROM outcome_reports WHERE delivery_id=? AND event=? AND stage='outcome' AND reported_on<=? ORDER BY reported_on DESC LIMIT 1", (d["delivery_id"], req["success_event"], ao))
        s = q("secondary_reports.sqlite", "SELECT * FROM secondary_reports WHERE delivery_id=? AND metric=? AND reported_on<=? ORDER BY reported_on DESC LIMIT 1", (d["delivery_id"], req["secondary_metric"], ao))
        if not o or o[0]["count"] is None:
            pending = True
        else:
            outs += o[0]["count"]
            spend += d["spend_usd"]
        if not s or s[0]["numerator"] is None:
            pending = True
        else:
            sn += s[0]["numerator"]
            sd += s[0]["denominator"]
    rate = 100 * sn / sd if sd else None
    ok = None if rate is None or pending else (rate <= float(req["secondary_limit_pct"]) if req["secondary_operator"] == "<=" else rate >= float(req["secondary_limit_pct"]))
    return {"outs": outs, "cpo": spend / outs if outs else None, "rate": rate, "meets": ok, "pending": pending, "n": len(dels)}


def limits_for(req, ad, scope):
    rows = q("ad_limits.sqlite", "SELECT * FROM ad_limits WHERE scope_id=? AND ad_id=? AND effective_on<=? AND reported_on<=? ORDER BY effective_on DESC, reported_on DESC LIMIT 1", (scope, ad, req["as_of"], req["as_of"]))
    return rows[0] if rows else None


def check_case(req, row, trace):
    hard, soft, steps = [], [], []
    try:
        arrays = {c: json.loads(row[c]) for c in JSON_COLS}
        assert all(isinstance(v, list) for v in arrays.values())
    except Exception as e:
        return ["a JSON column is not a valid array: " + str(e)[:80]], [], ["schema"]
    steps.append("schema ok")
    budget, ao = float(req["budget_usd"]), req["as_of"]
    allocs = arrays["allocations_json"]
    total = sum(a["allocation_usd"] for a in allocs)
    if abs(total + float(row["unallocated_budget_usd"]) - budget) > 0.011:
        hard.append(f"budget does not reconcile: {total}+{row['unallocated_budget_usd']} != {budget}")
    # decision
    per_scope = defaultdict(float)
    for a in allocs:
        ad, sc, amt = a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]
        s = q("case_scopes.sqlite", "SELECT * FROM case_scopes WHERE scope_id=?", (sc,))
        ad_row = q("ads.sqlite", "SELECT * FROM ads WHERE ad_id=?", (ad,))
        if not s or s[0]["case_id"] != req["case_id"] or not s[0]["eligible"]:
            hard.append(f"{ad}@{sc}: scope not eligible for this case")
            continue
        if not ad_row or ad_row[0]["campaign_id"] != req["campaign_id"] or ad_row[0]["ad_source"] != "campaign":
            hard.append(f"{ad}: not a campaign ad for this client")
        per_scope[sc] += amt
        lim = limits_for(req, ad, sc)
        if lim and lim["max_spend_usd"] is not None and amt > lim["max_spend_usd"] + 1e-9:
            hard.append(f"{ad}@{sc}: ${amt} over ad limit ${lim['max_spend_usd']}")
        r = recompute(req, ad, sc)
        if r["meets"] is not True:
            hard.append(f"{ad}@{sc}: secondary limit not met/established when recomputed (rate={r['rate']}, pending={r['pending']})")
        if not r["outs"]:
            hard.append(f"{ad}@{sc}: no confirmed outcomes")
        m = re.search(r"at least (\d+) confirmed", req["question"])
        if m and r["outs"] < int(m.group(1)):
            hard.append(f"{ad}@{sc}: {r['outs']} outcomes < required {m.group(1)}")
        for dm in arrays["decision_metrics_json"]:
            if dm["ad_variant_id"] == ad and dm["scope"]["scope_id"] == sc and dm["primary"]["name"] == "cost_per_outcome" and r["cpo"] is not None and dm["primary"]["value"] is not None:
                if abs(dm["primary"]["value"] - r["cpo"]) > 0.011:
                    hard.append(f"{ad}@{sc}: reported cost/outcome {dm['primary']['value']} != recomputed {r['cpo']:.2f}")
    for sc, u in per_scope.items():
        cap = q("case_scopes.sqlite", "SELECT max_spend_usd FROM case_scopes WHERE scope_id=?", (sc,))[0]["max_spend_usd"]
        if cap is not None and u > cap + 1e-9:
            hard.append(f"scope {sc}: ${u} over scope cap ${cap}")
    steps.append(f"{len(allocs)} allocations rechecked")
    if not allocs and float(row["unallocated_budget_usd"]) == budget:
        soft.append("nothing funded; confirm that is justified")
    # evidence
    retrieved = set(trace.get("retrieved_ids", [])) if trace else set()
    for ref in arrays["evidence_refs_json"]:
        sid = ref["source_id"]
        if sid in (req["case_id"], req["campaign_id"]):
            continue
        if trace and sid not in retrieved:
            hard.append(f"citation {sid} was never retrieved")
        for pre, db, tbl, key, datecol in ID_TABLES:
            if sid.startswith(pre):
                rec = q(db, f'SELECT * FROM {tbl} WHERE {key}=?', (sid,))
                if not rec:
                    hard.append(f"citation {sid} does not exist")
                elif datecol and rec[0][datecol] > ao:
                    hard.append(f"citation {sid} post-dates as_of ({rec[0][datecol]} > {ao})")
                break
        else:
            if not sid.startswith("ab-test_"):
                soft.append(f"unrecognised source id {sid}")
    steps.append(f"{len(arrays['evidence_refs_json'])} citations checked")
    # comparisons
    for c in arrays["comparisons_json"]:
        if c.get("status") == "analyzed":
            rows = q("ab_tests.sqlite", "SELECT * FROM ab_tests WHERE comparison_id=?", (c.get("comparison_id"),))
            if not rows:
                hard.append(f"analyzed comparison {c.get('comparison_id')} not in dataset")
            elif max(r["reported_on"] for r in rows) > ao:
                hard.append(f"comparison {c['comparison_id']} reported after as_of")
            if not c.get("finding"):
                soft.append("analyzed comparison without finding")
        elif c.get("status") == "proposed":
            for k in ("arms", "varied", "held_fixed", "decision_rule"):
                if not c.get(k):
                    soft.append(f"proposed test missing {k}")
            if re.search(r"\$\d+.*(fee|per arm|test)|test.*\$\d+", req["question"], re.I) and "estimated_cost_usd" not in c:
                soft.append("question gives test prices but proposal has no estimated_cost_usd")
        else:
            soft.append("comparison with unknown status")
    if re.search(r"\b(compar|A/B|test)\b", req["question"], re.I) and not arrays["comparisons_json"]:
        soft.append("question mentions a comparison/test but comparisons_json is empty")
    # creative claims need inspection
    if trace:
        inspected = {e["arguments"].get("ad_id") for e in trace["events"] if e["type"] == "tool" and e["name"] in ("inspect_creative", "get_video_segments")}
        for cr in arrays["creative_recommendations_json"]:
            if cr.get("reference") and cr.get("ad_variant_id") and cr["ad_variant_id"] not in inspected:
                soft.append(f"creative reference for {cr['ad_variant_id']} without inspecting it")
        names = [e["name"] for e in trace["events"] if e["type"] == "tool"]
        if "get_case_overview" not in names or "get_campaign_brief" not in names:
            soft.append("brief/overview not both retrieved")
        if trace.get("mode") == "fallback":
            soft.append("deterministic fallback used: " + (trace.get("fallback_reason") or "")[:90])
        steps.append("trace: " + ", ".join(dict.fromkeys(names)))
    if len(row["rationale"].split()) < 8:
        soft.append("rationale too short")
    return hard, soft, steps


def judge_all(reqs, rows, traces, workers):
    import llm
    from concurrent.futures import ThreadPoolExecutor
    client = llm.make_client()
    P = ("Grade a marketing budget plan. Return JSON {\"grounded\":1-5,\"comparison_support\":1-5,\"creative_support\":1-5,\"issues\":[str]}. "
         "grounded = do rationale/claims follow from the retrieved evidence; comparison_support = comparison findings/test designs follow from data and address cost/timing if asked; "
         "creative_support = creative claims cite real details. Use 5 if the section is empty and not needed.\n")

    def one(cid):
        t = traces.get(cid)
        ev = [e["result"][:2500] for e in (t or {}).get("events", []) if e["type"] == "tool" and e["name"] in ("get_case_overview", "get_comparisons", "inspect_creative")]
        msg = P + json.dumps({"request": reqs[cid]["question"], "plan": rows[cid], "evidence": ev})[:14000]
        try:
            r = client.chat([{"role": "user", "content": msg}], kind="text", max_tokens=500, case_id="judge:" + cid)
            s = r["message"]["content"] or ""
            return cid, json.loads(s[s.find("{"): s.rfind("}") + 1])
        except Exception as e:
            return cid, {"error": str(e)[:80]}
    with ThreadPoolExecutor(workers) as ex:
        return dict(ex.map(one, list(rows)))


def usage_report(n_requests, out):
    recs = [json.loads(l) for l in config.USAGE_LOG.read_text().splitlines() if l.strip()] if config.USAGE_LOG.exists() else []
    recs = [r for r in recs if not str(r.get("case_id", "")).startswith("judge:")]
    by = defaultdict(lambda: Counter())
    for r in recs:
        k = (r.get("provider") or "OpenRouter", r["model"], r["kind"])
        by[k]["calls"] += 1
        by[k]["in"] += r["prompt_tokens"]
        by[k]["out"] += r["completion_tokens"]
        by[k]["cost"] += r["cost_usd"]
    T = Counter()
    for c in by.values():
        T.update(c)
    L = ["# Token usage and cost", "", "Source: `evaluation/usage_log.jsonl` from the run that produced `output.csv`. Gateway: OpenRouter. "
         "Cost is the figure OpenRouter reports per call (or tokens x listed price when absent).", "",
         "| Provider | Model | Purpose | Calls | Input tokens | Output tokens | Est. cost (USD) |", "|---|---|---|---:|---:|---:|---:|"]
    for (p, m, k), c in sorted(by.items()):
        L.append(f"| {p} | {m} | {k} | {c['calls']} | {c['in']:,} | {c['out']:,} | {c['cost']:.4f} |")
    tot = T["in"] + T["out"]
    L += ["", f"**Totals:** {T['calls']} model calls, {T['in']:,} input + {T['out']:,} output = {tot:,} tokens, estimated cost ${T['cost']:.4f}.", "",
          f"**Per request ({n_requests} requests):** {tot / max(n_requests, 1):,.0f} tokens, ${T['cost'] / max(n_requests, 1):.5f}, {T['calls'] / max(n_requests, 1):.2f} calls.", ""]
    if not recs:
        L.append("_No model calls were logged (offline/dry run or cached traces). Re-run `python3 code/main.py --fresh` to regenerate._")
    out.write_text("\n".join(L) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=str(config.OUTPUT_CSV))
    ap.add_argument("--traces", default=str(config.TRACE_DIR))
    ap.add_argument("--sample", action="store_true", help="evaluate sample requests instead of the scored set")
    ap.add_argument("--judge", action="store_true", help="add an LLM-as-judge pass (uses the configured MODEL)")
    ap.add_argument("--report-dir", default=str(config.CODE_DIR / "evaluation"))
    a = ap.parse_args()
    reqs = {}
    fname = "sample_marketing_requests.csv" if a.sample else "marketing_requests.csv"
    with open(DS / fname, newline="", encoding="utf-8") as f:
        reqs = {r["case_id"]: r for r in csv.DictReader(f)}
    with open(a.output, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        rows = {r["case_id"]: r for r in rd}
        header = rd.fieldnames
    traces = {c: json.loads(p.read_text(encoding="utf-8")) for c in reqs if (p := Path(a.traces) / f"{c}.json").exists()}
    verdicts, global_issues = {}, []
    if header != ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]:
        global_issues.append("header does not match the contract")
    if set(rows) != set(reqs):
        global_issues.append(f"case coverage mismatch: missing {len(set(reqs) - set(rows))}, extra {len(set(rows) - set(reqs))}")
    for cid, req in reqs.items():
        if cid not in rows:
            verdicts[cid] = ("FAIL", ["no output row"], [], [])
            continue
        hard, soft, steps = check_case(req, rows[cid], traces.get(cid))
        verdicts[cid] = ("FAIL" if hard else "WARN" if soft else "PASS", hard, soft, steps)
    judged = judge_all(reqs, rows, traces, config.MAX_WORKERS) if a.judge else {}
    for cid, j in judged.items():
        low = [k for k in ("grounded", "comparison_support", "creative_support") if isinstance(j.get(k), (int, float)) and j[k] < 3]
        if low and verdicts[cid][0] == "PASS":
            verdicts[cid] = ("WARN", [], [f"judge scored {k} low" for k in low] + j.get("issues", [])[:2], verdicts[cid][3])
    cnt = Counter(v[0] for v in verdicts.values())
    issue_types = Counter(re.sub(r"[\w.\-@$]+\d[\w.\-@$]*", "#", s)[:70] for v in verdicts.values() for s in v[1] + v[2])
    rep = Path(a.report_dir)
    rep.mkdir(parents=True, exist_ok=True)
    L = ["# Evaluation", "", f"Evaluated `{Path(a.output).name}` against `{fname}` ({len(reqs)} requests). Metrics were re-derived from the raw SQLite files, "
         "independent of the agent's tools.", "", "## Summary", "", f"- PASS {cnt['PASS']} / WARN {cnt['WARN']} / FAIL {cnt['FAIL']}"]
    L += [f"- GLOBAL: {g}" for g in global_issues]
    fb = sum(1 for t in traces.values() if t.get("mode") == "fallback")
    L += [f"- Cases that used the deterministic fallback: {fb}", f"- LLM judge: {'enabled' if a.judge else 'not run'}", "",
          "## What is checked", "",
          "- **Evidence:** brief and overview retrieved; every citation exists, was retrieved in the case trace, and is not dated after `as_of`.",
          "- **Reasoning:** reported cost per outcome matches an independent recomputation; analyzed comparisons exist and were reported by `as_of`; proposed tests carry arms, varied, held_fixed, decision_rule and cost fields when prices are in the question; creative references have an inspected ad behind them.",
          "- **Decision:** budget reconciles; scopes eligible for the case; scope caps and ad limits (effective by `as_of`) respected; secondary limit met and confirmed on recomputation; minimum-outcome rule respected.",
          "", "## Most common findings", ""]
    L += [f"- {n}x {k}" for k, n in issue_types.most_common(10)] or ["- none"]
    L += ["", "## Verdict per case", "", "| case_id | verdict | reason | steps |", "|---|---|---|---|"]
    for cid, (v, hard, soft, steps) in verdicts.items():
        reason = "; ".join(hard + soft)[:300] or "all checks passed"
        j = judged.get(cid)
        if j and "grounded" in j:
            reason += f" [judge g={j['grounded']} c={j.get('comparison_support')} cr={j.get('creative_support')}]"
        L.append(f"| {cid} | {v} | {reason.replace('|', '/')} | {'; '.join(steps).replace('|', '/')} |")
    (rep / "evaluation.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    usage_report(len(rows), rep / "usage_report.md")
    print(f"PASS {cnt['PASS']} WARN {cnt['WARN']} FAIL {cnt['FAIL']} -> {rep / 'evaluation.md'}")


if __name__ == "__main__":
    main()
