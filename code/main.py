"""Generate output.csv for every scored request.

  python3 code/main.py                    # full run -> ./output.csv  (resumable)
  python3 code/main.py --sample           # the 37 sample requests -> ./sample_run_output.csv
  python3 code/main.py --cases case_36 case_37
  python3 code/main.py --dry-run          # offline mock LLM (smoke test, no API calls)
  python3 code/main.py --list-models      # show the pool MODEL=auto would use
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--cases", nargs="*")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=config.MAX_WORKERS)
    ap.add_argument("--fresh", action="store_true", help="ignore saved traces and reset the usage log")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--list-models", action="store_true")
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.dry_run:
        config.BACKEND = "mock"

    import llm
    from agent.agent import run_case
    from agent.plan import COLUMNS, to_csv_row
    from tools.data import get_data

    if a.list_models:
        for m in llm.Pool(config.MODEL).models():
            print(m["id"])
        return 0

    data = get_data()
    ids = a.cases or (data.sample_ids if a.sample else data.scored_ids)
    ids = ids[: a.limit] if a.limit else ids
    out_path = Path(a.out) if a.out else (config.ROOT / ("sample_run_output.csv" if a.sample or a.cases else "output.csv"))
    trace_dir = config.TRACE_DIR / ("dry_run" if a.dry_run else "")
    trace_dir.mkdir(parents=True, exist_ok=True)
    if a.fresh or not any(trace_dir.glob("*.json")):
        llm.reset_usage_log()

    client = llm.make_client()
    traces: dict[str, dict] = {}
    todo = []
    for cid in ids:
        p = trace_dir / f"{cid}.json"
        if p.exists() and not a.fresh:
            traces[cid] = json.loads(p.read_text(encoding="utf-8"))
        else:
            todo.append(cid)
    print(f"{len(ids)} requests, {len(traces)} cached, {len(todo)} to run, workers={a.workers}, model={config.MODEL if not a.dry_run else 'mock'}")

    def work(cid):
        t = run_case(data.requests[cid], client)
        (trace_dir / f"{cid}.json").write_text(json.dumps(t, ensure_ascii=False), encoding="utf-8")
        return cid, t

    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        futs = [ex.submit(work, c) for c in todo]
        for i, f in enumerate(as_completed(futs), 1):
            cid, t = f.result()
            traces[cid] = t
            print(f"[{i}/{len(todo)}] {cid} mode={t['mode']} models={sorted(set(t['models'])) or '-'}", flush=True)

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        for cid in ids:
            w.writerow(to_csv_row(traces[cid]["row"]))
    fb = sum(1 for c in ids if traces[c]["mode"] == "fallback")
    print(f"wrote {len(ids)} rows to {out_path} ({fb} used the deterministic fallback)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
