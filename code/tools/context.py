"""Per-case evidence tools. Every query is filtered by the request's as_of date so the agent
cannot see later data. Also records which source IDs were retrieved (used to validate citations)."""
from __future__ import annotations

import ast
import operator as op
import re
from collections import defaultdict
from datetime import date, timedelta

from tools.data import get_data

_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "ten": 10,
        "fourteen": 14, "thirty": 30, "sixty": 60, "ninety": 90}


def required_window(metric: str):
    m = re.search(r"(\d+|[a-z]+)[_-]day", metric)
    if not m:
        return None
    t = m.group(1)
    return int(t) if t.isdigit() else _NUM.get(t)


def num(x):
    if x is None:
        return None
    x = round(float(x), 2)
    return int(x) if x == int(x) else x


def latest(rows, as_of, **flt):
    ok = [r for r in rows if r["reported_on"] <= as_of and all(r.get(k) == v for k, v in flt.items())]
    return max(ok, key=lambda r: (r["reported_on"], r.get("report_id", ""))) if ok else None


_OPS = {ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul, ast.Div: op.truediv, ast.Pow: op.pow,
        ast.USub: op.neg, ast.Mod: op.mod}


def safe_eval(expr: str):
    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        raise ValueError("unsupported expression")
    return ev(ast.parse(expr, mode="eval").body)


class CaseContext:
    def __init__(self, req: dict):
        self.d = get_data()
        self.req = req
        self.case_id, self.as_of = req["case_id"], req["as_of"]
        self.campaign = req["campaign_id"]
        self.budget = float(req["budget_usd"])
        self.event, self.sec_metric = req["success_event"], req["secondary_metric"]
        self.sec_op, self.sec_limit = req["secondary_operator"], float(req["secondary_limit_pct"])
        self.seen: dict[str, str] = {self.case_id: "request", self.campaign: "campaign brief"}
        m = re.search(r"at least (\d+) confirmed", req["question"])
        self.min_outcomes = int(m.group(1)) if m else 0
        self._pairs = None

    # ---- brief ----
    def brief(self) -> dict:
        return {"campaign_id": self.campaign, "brief_markdown": self.d.briefs.get(self.campaign, "not found")}

    # ---- scopes / limits ----
    def scope_cap(self, s):
        return float(s["max_spend_usd"]) if s["eligible"] and s["max_spend_usd"] is not None else 0.0

    def ad_limit(self, scope_id, ad_id):
        rows = [r for r in self.d.limits.get((scope_id, ad_id), []) if r["effective_on"] <= self.as_of and r["reported_on"] <= self.as_of]
        return max(rows, key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"])) if rows else None

    def future_limits(self, scope_id, ad_id):
        return [r["limit_id"] for r in self.d.limits.get((scope_id, ad_id), []) if r["effective_on"] > self.as_of or r["reported_on"] > self.as_of]

    # ---- per-delivery metrics ----
    def delivery_eval(self, dl):
        did = dl["delivery_id"]
        o = latest(self.d.outcomes[did], self.as_of, event=self.event, stage="outcome")
        s = latest(self.d.secondary[did], self.as_of, metric=self.sec_metric)
        return o, s

    def pair(self, ad_id, scope_id) -> dict:
        s = self.d.scopes[scope_id]
        dels = [x for x in self.d.deliv_by_pair.get((scope_id, ad_id), []) if x["delivery_date"] <= self.as_of]
        spend = sum(x["spend_usd"] for x in dels)
        out_n, out_spend, pend_o, miss_o, o_ids, o_settle, defs = 0, 0.0, False, False, [], None, set()
        sn, sd, pend_s, miss_s, partial, s_ids, s_settle, wins = 0, 0, False, False, False, [], None, set()
        req_w = required_window(self.sec_metric)
        for x in dels:
            o, sec = self.delivery_eval(x)
            if o is None:
                miss_o = True
            else:
                o_ids.append(o["report_id"])
                if o["measurement_definition"]:
                    defs.add(o["measurement_definition"])
                if o["count"] is None:
                    pend_o, o_settle = True, o["settles_on"]
                else:
                    out_n += o["count"]
                    out_spend += x["spend_usd"]
            if sec is None:
                miss_s = True
            else:
                s_ids.append(sec["report_id"])
                wins.add(sec["window_days"])
                if sec["numerator"] is None:
                    pend_s, s_settle = True, sec["settles_on"]
                else:
                    sn += sec["numerator"]
                    sd += sec["denominator"]
                    if req_w and sec["window_days"] < req_w:
                        partial = True
        if not dels:
            o_status = "unavailable"
        elif pend_o:
            o_status = "pending"
        elif miss_o and out_n == 0:
            o_status = "unavailable"
        else:
            o_status = "confirmed"
        if not dels or (miss_s and sd == 0 and not pend_s):
            s_status = "unavailable"
        elif pend_s:
            s_status = "pending"
        elif sd == 0:
            s_status = "unavailable"
        elif partial:
            s_status = "partial_window"
        else:
            s_status = "confirmed"
        cpo = round(out_spend / out_n, 2) if out_n else None
        p_status = o_status if cpo is not None or o_status != "confirmed" else "unavailable"
        sec_val = round(100 * sn / sd, 2) if sd else None
        meets = None
        if s_status == "confirmed" and sec_val is not None:
            meets = sec_val <= self.sec_limit if self.sec_op == "<=" else sec_val >= self.sec_limit
        lim = self.ad_limit(scope_id, ad_id)
        cap = self.scope_cap(s)
        if lim and lim["max_spend_usd"] is not None:
            cap = min(cap, float(lim["max_spend_usd"]))
        for i in [scope_id, ad_id] + [x["delivery_id"] for x in dels] + o_ids + s_ids + ([lim["limit_id"]] if lim else []):
            self.seen[i] = "retrieved"
        return {
            "ad_id": ad_id, "scope_id": scope_id, "region": s["region"], "eligible_scope": bool(s["eligible"]),
            "fundable_cap_usd": num(cap), "scope_cap_usd": num(self.scope_cap(s)),
            "ad_limit": ({"limit_id": lim["limit_id"], "max_spend_usd": lim["max_spend_usd"],
                          "remaining_capacity": lim["remaining_capacity"], "effective_on": lim["effective_on"],
                          "reason": lim["reason"]} if lim else None),
            "ignored_future_limits": self.future_limits(scope_id, ad_id) or None,
            "delivery_ids": [x["delivery_id"] for x in dels], "delivery_dates": sorted({x["delivery_date"] for x in dels}),
            "spend_usd": num(spend), "settled_spend_usd": num(out_spend), "impressions": sum(x["impressions"] for x in dels),
            "clicks": sum(x["clicks"] for x in dels),
            "outcome": {"event": self.event, "count": out_n if o_status != "unavailable" else None, "status": o_status,
                        "report_ids": o_ids, "settles_on": o_settle, "definition_notes": sorted(defs) or None},
            "primary": {"name": "cost_per_outcome", "value": cpo, "unit": "USD", "status": p_status},
            "secondary": {"name": self.sec_metric, "numerator": sn if sd else None, "denominator": sd if sd else None,
                          "value": sec_val, "unit": "percent", "status": s_status, "window_days": sorted(wins) or None,
                          "required_window_days": req_w, "report_ids": s_ids, "settles_on": s_settle,
                          "operator": self.sec_op, "limit": num(self.sec_limit), "meets_limit": meets},
        }

    def pairs(self) -> list[dict]:
        if self._pairs is None:
            keys = set()
            by_scope = {s["scope_id"] for s in self.d.scopes_by_case.get(self.case_id, [])}
            for (sc, ad) in list(self.d.deliv_by_pair) + list(self.d.limits):
                a = self.d.ads.get(ad)
                if sc in by_scope and a and a["campaign_id"] == self.campaign and a["ad_source"] == "campaign":
                    keys.add((ad, sc))
            self._pairs = [self.pair(a, s) for a, s in sorted(keys)]
        return self._pairs

    def overview(self) -> dict:
        scopes = [{k: s[k] for k in ("scope_id", "country", "region", "audience", "platform", "channel", "device", "os",
                                      "language", "age_band", "eligible", "max_spend_usd")}
                  for s in self.d.scopes_by_case.get(self.case_id, [])]
        for s in scopes:
            self.seen[s["scope_id"]] = "scope"
        pairs = self.pairs()
        fundable = [p for p in pairs if p["eligible_scope"]]
        ineligible = [{k: p[k] for k in ("ad_id", "scope_id", "region", "spend_usd")} | {"outcome_count": p["outcome"]["count"]}
                      for p in pairs if not p["eligible_scope"]]
        return {"request": {k: self.req[k] for k in ("case_id", "campaign_id", "as_of", "decision_deadline", "budget_usd", "objective",
                                                      "success_event", "secondary_metric", "secondary_operator", "secondary_limit_pct")},
                "min_confirmed_outcomes_rule": self.min_outcomes or None,
                "scopes": scopes, "fundable_pairs": fundable, "ineligible_pairs_do_not_fund": ineligible,
                "baseline_plan": self.baseline_plan()}

    # ---- deterministic baseline planner ----
    def baseline_plan(self) -> dict:
        ok = [p for p in self.pairs() if p["eligible_scope"] and p["secondary"]["meets_limit"] is True
              and p["primary"]["value"] is not None and p["primary"]["status"] == "confirmed"
              and (p["outcome"]["count"] or 0) >= max(self.min_outcomes, 1) and p["fundable_cap_usd"]]
        ok.sort(key=lambda p: p["primary"]["value"])
        left, used, alloc = self.budget, defaultdict(float), []
        for p in ok:
            sc = self.d.scopes[p["scope_id"]]
            cap = min(p["fundable_cap_usd"], self.scope_cap(sc) - used[p["scope_id"]], left)
            lim = p["ad_limit"]
            if lim and lim["remaining_capacity"] is not None:
                cap = min(cap, lim["remaining_capacity"] * p["primary"]["value"])
            cap = int(cap) if cap >= 1 else 0  # whole dollars, like the worked samples
            if cap <= 0:
                continue
            alloc.append({"ad_variant_id": p["ad_id"], "scope_id": p["scope_id"], "allocation_usd": cap})
            used[p["scope_id"]] += cap
            left -= cap
        return {"allocations": alloc, "unallocated_budget_usd": num(left),
                "note": "Ranked by cost per outcome among eligible pairs with a confirmed secondary result inside the limit. "
                        "Review against the question: objective may be net_value or max_confirmed_outcomes, terms may change."}

    # ---- comparisons ----
    def _arm_eval(self, rows):
        spend = outs = pend = sn = sd = 0
        dels = []
        for r in rows:
            dl = self.d.deliveries[r["delivery_id"]]
            if dl["delivery_date"] > self.as_of:
                continue
            dels.append(dl["delivery_id"])
            o, s = self.delivery_eval(dl)
            if o is None or o["count"] is None:
                pend += 1
            else:
                outs += o["count"]
                spend += dl["spend_usd"]
            if s is not None and s["numerator"] is not None:
                sn += s["numerator"]
                sd += s["denominator"]
            elif s is not None:
                pend += 1
            for rid in ([o["report_id"]] if o else []) + ([s["report_id"]] if s else []) + [dl["delivery_id"]]:
                self.seen[rid] = "retrieved"
        val = round(100 * sn / sd, 2) if sd else None
        meets = None if val is None or pend else (val <= self.sec_limit if self.sec_op == "<=" else val >= self.sec_limit)
        return {"delivery_ids": dels, "spend_usd": num(spend), "outcomes": outs,
                "cost_per_outcome": round(spend / outs, 2) if outs else None, "secondary_numerator": sn, "secondary_denominator": sd,
                "secondary_value_pct": val, "meets_limit": meets, "pending_items": pend}

    def comparisons(self) -> dict:
        scope_ids = {s["scope_id"] for s in self.d.scopes_by_case.get(self.case_id, [])}
        cids = set()
        for did, comps in self.d.ab_by_delivery.items():
            dl = self.d.deliveries[did]
            ad = self.d.ads.get(dl["ad_id"], {})
            if dl["scope_id"] in scope_ids or (ad.get("campaign_id") == self.campaign and ad.get("ad_source") == "peer"):
                cids.update(comps)
        out, hidden = [], []
        for cid in sorted(cids):
            rows = self.d.ab[cid]
            if max(r["reported_on"] for r in rows) > self.as_of:
                hidden.append(cid)
                continue
            arms = defaultdict(list)
            for r in rows:
                arms[r["arm_id"]].append(r)
            self.seen[cid] = "comparison"
            out.append({"comparison_id": cid, "reported_on": max(r["reported_on"] for r in rows),
                        "arms": {a: {"assignment_method": rs[0]["assignment_method"], "changed_element": rs[0]["changed_element"],
                                      "held_fixed": rs[0]["held_fixed"], **self._arm_eval(rs)} for a, rs in sorted(arms.items())}})
        return {"completed_comparisons": out, "not_yet_reported_as_of_cutoff": hidden}

    # ---- peers ----
    def peers(self) -> dict:
        rows = []
        for ad in self.d.ads.values():
            if ad["campaign_id"] == self.campaign and ad["ad_source"] == "peer":
                for dl in self.d.deliv_by_ad.get(ad["ad_id"], []):
                    if dl["delivery_date"] > self.as_of:
                        continue
                    sc = self.d.scopes[dl["scope_id"]]
                    outs = [r for r in self.d.outcomes[dl["delivery_id"]] if r["stage"] == "outcome" and r["reported_on"] <= self.as_of]
                    o = max(outs, key=lambda r: r["reported_on"]) if outs else None
                    secs = [r for r in self.d.secondary[dl["delivery_id"]] if r["reported_on"] <= self.as_of]
                    s = max(secs, key=lambda r: r["reported_on"]) if secs else None
                    self.seen.update({ad["ad_id"]: "peer ad", dl["delivery_id"]: "peer delivery"})
                    for r in (o, s):
                        if r:
                            self.seen[r["report_id"]] = "peer report"
                    rows.append({"ad_id": ad["ad_id"], "brand": ad["brand"], "delivery_id": dl["delivery_id"], "scope": {
                        k: sc[k] for k in ("country", "region", "audience", "platform", "channel", "language", "age_band")},
                        "spend_usd": dl["spend_usd"], "outcome_event": o and o["event"], "outcome_count": o and o["count"],
                        "outcome_report_id": o and o["report_id"], "measurement_definition": o and o["measurement_definition"],
                        "secondary_metric": s and s["metric"], "secondary": s and {"n": s["numerator"], "d": s["denominator"], "window_days": s["window_days"], "report_id": s["report_id"]},
                        "same_outcome_event": bool(o and o["event"] == self.event), "same_secondary_metric": bool(s and s["metric"] == self.sec_metric)})
        return {"peer_deliveries": rows[:25], "note": "Use as a benchmark only if event, metric, window, goal and audience are comparable."}

    # ---- helpers ----
    def video_segments(self, ad_id: str) -> dict:
        out = []
        for dl in self.d.deliv_by_ad.get(ad_id, []):
            for sg in sorted(self.d.segments.get(dl["delivery_id"], []), key=lambda r: r["segment_start_ms"]):
                if sg["reported_on"] > self.as_of:
                    continue
                self.seen[sg["segment_report_id"]] = "segment"
                self.seen[dl["delivery_id"]] = "retrieved"
                p0, p1 = sg["playbacks_at_start"], sg["playbacks_at_end"]
                out.append({"segment_report_id": sg["segment_report_id"], "delivery_id": dl["delivery_id"], "scope_id": dl["scope_id"],
                            "start": f"{sg['segment_start_ms'] // 60000:02d}:{(sg['segment_start_ms'] // 1000) % 60:02d}.{sg['segment_start_ms'] % 1000:03d}",
                            "end": f"{sg['segment_end_ms'] // 60000:02d}:{(sg['segment_end_ms'] // 1000) % 60:02d}.{sg['segment_end_ms'] % 1000:03d}",
                            "start_ms": sg["segment_start_ms"], "end_ms": sg["segment_end_ms"], "playbacks_at_start": p0,
                            "playbacks_at_end": p1, "retention_pct": round(100 * p1 / p0, 1) if p0 else None, "cta_clicks": sg["cta_clicks"]})
        return {"ad_id": ad_id, "segments": out}

    @staticmethod
    def calc(expression: str | None = None, date_add: dict | None = None) -> dict:
        res = {}
        if expression:
            try:
                res["value"] = round(safe_eval(expression), 4)
            except Exception as e:
                res["error"] = str(e)
        if date_add:
            res["date"] = (date.fromisoformat(date_add["date"]) + timedelta(days=int(date_add["days"]))).isoformat()
        return res

    def net_value(self, terms: dict) -> dict:
        rows = []
        for p in self.pairs():
            v = terms.get(p["ad_id"])
            if v is not None and p["eligible_scope"] and p["outcome"]["count"] is not None:
                n = p["outcome"]["count"]
                rows.append({"ad_id": p["ad_id"], "scope_id": p["scope_id"], "outcomes": n, "spend_usd": p["settled_spend_usd"],
                             "net_value_usd": num(n * v - p["settled_spend_usd"]), "net_value_per_spend_dollar": num((n * v - p["settled_spend_usd"]) / p["settled_spend_usd"]) if p["settled_spend_usd"] else None,
                             "meets_limit": p["secondary"]["meets_limit"]})
        return {"rows": sorted(rows, key=lambda r: -(r["net_value_per_spend_dollar"] or -1e9))}
