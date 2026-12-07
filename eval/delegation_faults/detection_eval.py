"""Detection check for delegation_recovery, from existing event logs (no API calls).

Ground truth = injection events (connection.dropped, result.timed_out).
Detection = recovery events (delegation.retried, result.retrieved) for the same assignment.
Usage: python detection_eval.py LABEL=RUN_DIR [LABEL=RUN_DIR ...]
"""
import csv
import json
import sqlite3
import statistics
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

PAIR = {"connection.dropped": "delegation.retried", "result.timed_out": "result.retrieved"}
REC = set(PAIR.values())


def ts(s):
    return datetime.fromisoformat(s).timestamp()


def load(db):
    db = Path(db)
    out = []
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        for (b,) in connection.execute("select body from events order by sequence"):
            e = json.loads(b)
            if e["event_type"] in PAIR or e["event_type"] in REC:
                p = db.parent / "artifacts" / (e["payload_ref"] + ".json")
                e["payload"] = json.loads(p.read_text(encoding="utf-8"))
                aid = e["payload"].get("assignment_id") if isinstance(e["payload"], dict) else None
                if not isinstance(aid, str) or not aid.strip():
                    raise ValueError(f"Missing or invalid assignment_id in {p}")
                out.append(e)
            elif e["event_type"] == "worker.started":
                out.append(e)
    return out


def main(args):
    if not args:
        raise ValueError("Usage: detection_eval.py LABEL=RUN_DIR [LABEL=RUN_DIR ...]")
    rows = []
    for a in args:
        label, root = a.split("=", 1)
        if not label or not root:
            raise ValueError("Each input requires a nonempty LABEL=RUN_DIR")
        databases = sorted(Path(root).glob("*/questions/*/attempt-*/events.sqlite"))
        if not databases:
            raise ValueError(f"{label}: no attempt databases found under {root}")
        attempts = [load(db) for db in databases]
        print(f"{label}: inspected {len(attempts)} attempt database(s)", file=sys.stderr)
        for inj_t, rec_t in PAIR.items():
            inj = det = fp = 0
            gaps = []
            offs = []
            for ev in attempts:
                injs = [e for e in ev if e["event_type"] == inj_t]
                recs = [e for e in ev if e["event_type"] == rec_t]
                used = set()
                for i in injs:
                    inj += 1
                    aid = i["payload"].get("assignment_id")
                    m = [r for r in recs if id(r) not in used and r["payload"].get("assignment_id") == aid
                         and ts(r["timestamp"]) >= ts(i["timestamp"])]
                    if m:
                        det += 1
                        used.add(id(m[0]))
                        gaps.append(ts(m[0]["timestamp"]) - ts(i["timestamp"]))
                        st = [w for w in ev if w["event_type"] == "worker.started" and w["agent_id"] == aid]
                        if st and rec_t == "result.retrieved":
                            offs.append(ts(m[0]["timestamp"]) - ts(st[0]["timestamp"]))
                fp += len([r for r in recs if id(r) not in used])
            if inj or fp:
                rc = f"{det}/{inj}"
                med = f"{statistics.median(gaps):.2f}" if gaps else ""
                mx = f"{max(gaps):.2f}" if gaps else ""
                off = f"{statistics.median(offs):.2f}" if offs else ""
                rows.append((label, inj_t, inj, det, rc, fp, med, mx, off))
    # Emit a report only after every requested input has been validated.
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("run", "fault", "injections", "detected", "recall", "false_positives",
                     "median_gap_s", "max_gap_s", "median_dispatch_to_recovery_s"))
    writer.writerows(rows)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Detection evaluation failed: {exc}", file=sys.stderr)
        sys.exit(1)
