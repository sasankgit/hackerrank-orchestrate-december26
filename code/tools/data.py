"""In-memory read-only access to the dataset."""
from __future__ import annotations

import csv
import re
import sqlite3
from collections import defaultdict
from functools import lru_cache

import config


def _rows(db: str, table: str) -> list[dict]:
    con = sqlite3.connect(f"file:{config.DATASET / db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
    finally:
        con.close()


class Data:
    def __init__(self):
        D = config.DATASET
        self.ads = {r["ad_id"]: r for r in _rows("ads.sqlite", "ads")}
        self.scopes = {r["scope_id"]: r for r in _rows("case_scopes.sqlite", "case_scopes")}
        self.scopes_by_case = defaultdict(list)
        for s in self.scopes.values():
            if s["case_id"]:
                self.scopes_by_case[s["case_id"]].append(s)
        self.deliveries = {r["delivery_id"]: r for r in _rows("delivery_report.sqlite", "delivery_report")}
        self.deliv_by_pair = defaultdict(list)
        self.deliv_by_ad = defaultdict(list)
        for d in self.deliveries.values():
            self.deliv_by_pair[(d["scope_id"], d["ad_id"])].append(d)
            self.deliv_by_ad[d["ad_id"]].append(d)
        self.outcomes = defaultdict(list)
        for r in _rows("outcome_reports.sqlite", "outcome_reports"):
            self.outcomes[r["delivery_id"]].append(r)
        self.secondary = defaultdict(list)
        for r in _rows("secondary_reports.sqlite", "secondary_reports"):
            self.secondary[r["delivery_id"]].append(r)
        self.limits = defaultdict(list)
        for r in _rows("ad_limits.sqlite", "ad_limits"):
            self.limits[(r["scope_id"], r["ad_id"])].append(r)
        self.ab = defaultdict(list)
        self.ab_by_delivery = defaultdict(list)
        for r in _rows("ab_tests.sqlite", "ab_tests"):
            self.ab[r["comparison_id"]].append(r)
            self.ab_by_delivery[r["delivery_id"]].append(r["comparison_id"])
        self.segments = defaultdict(list)
        for r in _rows("video_segment_metrics.sqlite", "video_segment_metrics"):
            self.segments[r["delivery_id"]].append(r)
        self.requests: dict[str, dict] = {}
        self.sample_ids: list[str] = []
        self.scored_ids: list[str] = []
        for fname, bucket in (("sample_marketing_requests.csv", self.sample_ids), ("marketing_requests.csv", self.scored_ids)):
            with open(D / fname, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    self.requests[r["case_id"]] = r
                    bucket.append(r["case_id"])
        self.briefs: dict[str, str] = {}
        for p in (D / "campaign_briefs").glob("*.md"):
            t = p.read_text(encoding="utf-8")
            m = re.search(r"Campaign ID\*\*\s*`(campaign_\d+)`", t)
            if m:
                self.briefs[m.group(1)] = t


@lru_cache(maxsize=1)
def get_data() -> Data:
    return Data()
