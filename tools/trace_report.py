"""Summarise data/traces.jsonl written by tracing.py.

  python3 tools/trace_report.py                  # all users
  python3 tools/trace_report.py --user mig       # only tag "mig"
  python3 tools/trace_report.py --exclude mig    # everyone except "mig"
  python3 tools/trace_report.py --since 2026-12-01 --path /api/lookup
"""
import argparse
import json
import os
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p / 100 * len(xs)))] if xs else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=os.environ.get(
        "NOSYNABO_TRACE_FILE", os.path.join(HERE, "..", "data", "traces.jsonl")))
    ap.add_argument("--user", action="append", default=[])
    ap.add_argument("--exclude", action="append", default=[])
    ap.add_argument("--path")
    ap.add_argument("--since")
    a = ap.parse_args()

    recs = []
    for f in (a.file + ".1", a.file):
        if os.path.exists(f):
            with open(f, encoding="utf-8") as fh:
                recs += [json.loads(line) for line in fh if line.strip()]
    recs = [r for r in recs
            if (not a.user or r["user"] in a.user)
            and r["user"] not in a.exclude
            and (not a.path or r["path"] == a.path)
            and (not a.since or r["ts"] >= a.since)]
    if not recs:
        print("no matching traces")
        return

    users = Counter(r["user"] for r in recs)
    print(f"{len(recs)} requests, {len(users)} users: "
          + ", ".join(f"{u}={n}" for u, n in users.most_common(10)))

    by_path = defaultdict(list)
    for r in recs:
        by_path[r["path"]].append(r)
    for path, rs in sorted(by_path.items(), key=lambda kv: -sum(r["total_ms"] for r in kv[1])):
        tot = [r["total_ms"] for r in rs]
        total_sum = sum(tot)
        errors = sum(1 for r in rs if r["status"] >= 500)
        print(f"\n== {path}  n={len(rs)}  p50={pct(tot, 50):.0f}ms  p95={pct(tot, 95):.0f}ms  "
              f"max={max(tot):.0f}ms  5xx={errors}  net={sum(r['net_ms'] for r in rs) / total_sum:.0%}")
        steps = defaultdict(lambda: {"req": 0, "n": 0, "ms": [], "cpu": 0.0})
        for r in rs:
            for k, v in r["steps"].items():
                s = steps[k]
                s["req"] += 1
                s["n"] += v["n"]
                s["ms"].append(v["ms"])
                s["cpu"] += v["cpu_ms"]
        print(f"   {'step':32} {'in req':>6} {'calls':>6} {'p50 ms':>7} {'p95 ms':>7} {'% time':>7} {'cpu ms':>7}")
        for k, s in sorted(steps.items(), key=lambda kv: -sum(kv[1]["ms"])):
            print(f"   {k:32} {s['req']:6} {s['n']:6} {pct(s['ms'], 50):7.0f} {pct(s['ms'], 95):7.0f} "
                  f"{sum(s['ms']) / total_sum:7.1%} {s['cpu']:7.0f}")


if __name__ == "__main__":
    main()
