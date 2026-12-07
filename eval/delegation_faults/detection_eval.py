"""Detection check for delegation_recovery, from existing event logs (no API calls).

Ground truth = injection events (connection.dropped, result.timed_out).
Detection = recovery events (delegation.retried, result.retrieved) for the same assignment.
Usage: python detection_eval.py LABEL=RUN_DIR [LABEL=RUN_DIR ...]
"""
import glob, json, os, sqlite3, statistics, sys
from datetime import datetime

PAIR = {"connection.dropped": "delegation.retried", "result.timed_out": "result.retrieved"}
REC = set(PAIR.values())


def ts(s):
    return datetime.fromisoformat(s).timestamp()


def load(db):
    d = os.path.dirname(db)
    out = []
    for (b,) in sqlite3.connect(db).execute("select body from events order by sequence"):
        e = json.loads(b)
        if e["event_type"] in PAIR or e["event_type"] in REC or e["event_type"] == "worker.started":
            p = os.path.join(d, "artifacts", e["payload_ref"] + ".json")
            e["payload"] = json.load(open(p)) if os.path.exists(p) else {}
            out.append(e)
    return out


def main(args):
    print("run,fault,injections,detected,recall,false_positives,median_gap_s,max_gap_s,median_dispatch_to_recovery_s")
    for a in args:
        label, root = a.split("=", 1)
        for inj_t, rec_t in PAIR.items():
            inj = det = fp = 0
            gaps = []
            offs = []
            for db in glob.glob(os.path.join(root, "*/questions/*/attempt-*/events.sqlite")):
                ev = load(db)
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
                print(f"{label},{inj_t},{inj},{det},{rc},{fp},{med},{mx},{off}")


main(sys.argv[1:])
