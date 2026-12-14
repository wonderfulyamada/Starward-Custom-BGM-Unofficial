"""Score awakening event timestamps against independently reviewed match intervals."""
import argparse
import json
import math
from pathlib import Path
import zipfile


def evaluate(rows, truth, tolerance=1.0):
    if truth.get("source") != "manual_video_review":
        raise ValueError("independent manual video review is required")
    if not math.isfinite(tolerance) or tolerance <= 0:
        raise ValueError("invalid tolerance")
    coverage = {}
    for item in truth["coverage"]:
        match, a, b = item["match"], float(item["from"]), float(item["to"])
        if type(match) is not int or match < 1 or not all(map(math.isfinite, (a,b))) or a >= b:
            raise ValueError("invalid review coverage")
        coverage.setdefault(match, []).append((a,b))
    if not coverage:
        raise ValueError("no independently reviewed coverage")
    for intervals in coverage.values():
        intervals.sort()
        if any(a <= previous_b for (_,previous_b),(a,_) in zip(intervals,intervals[1:])):
            raise ValueError("overlapping coverage")

    def covered(match,t):
        return any(a <= t <= b for a,b in coverage.get(match, ()))

    gold = []
    for event in truth["events"]:
        match, kind, t = event["match"], event["kind"], float(event["t"])
        if kind not in ("START","END") or not covered(match,t):
            raise ValueError("gold event outside reviewed coverage")
        gold.append((match,kind,t))
    if len(set(gold)) != len(gold):
        raise ValueError("duplicate gold event")
    starts = [r for r in rows if r.get("type") == "session_start"]
    if len(starts) != 1 or not starts[0].get("session") or truth.get("session") != starts[0]["session"]:
        raise ValueError("manual labels must identify the exact session")
    candidates = {"legacy": [], "rules": [], "model": []}
    lost = {"rules":0,"model":0}
    for row in rows:
        if row.get("type") == "legacy_transition":
            before,after = row["before"], row["after"]
            kind = ("START" if before in ("BATTLE","READY") and after == "AWAKENING"
                    else "END" if before == "AWAKENING" and after == "BATTLE" else None)
            if kind:
                candidates["legacy"].append((row["match"],kind,row["t"]))
        for mode, events in row.get("events",{}).items():
            for kind in events:
                if kind == "TRACKING_LOST":
                    lost[mode] += int(covered(row["match"],row["t"]))
                elif kind in ("START","END"):
                    candidates[mode].append((row["match"],kind,row["t"]))
    edges = {(r["match"],r["episode"]) for r in rows if r.get("type")=="input_edge" and covered(r["match"],r["t"])}
    armed = {(r["match"],r["episode"]) for r in rows if r.get("armed")}
    def latency(field):
        values=sorted(float(r[field]) for r in rows if field in r and math.isfinite(float(r[field])))
        if not values:
            return None
        return {"n":len(values),"median":values[(len(values)-1)//2],
                "p95":values[math.ceil(.95*len(values))-1],"max":values[-1]}
    report = {"session":starts[0]["session"],"tolerance_seconds": tolerance, "coverage":truth["coverage"],
              "input_edges_in_coverage":len(edges), "input_edges_without_armed_sample":len(edges-armed),
              "processing_ms":latency("duration_ms"),"queue_age_ms":latency("queue_age_ms"),
              "source":"declared manual video review; independence is not automatically verified",
              "results":{}}
    for mode,pred in candidates.items():
        if mode == "model" and not starts[0].get("model"):
            report["results"][mode] = {"status":"not_enabled"}
            continue
        result = {"unreviewed_predictions":sum(not covered(m,t) for m,_,t in pred)}
        if mode in lost:
            result["tracking_lost"] = lost[mode]
        for kind in ("START","END"):
            matches, missing, extra = [], [], []
            for match,intervals in coverage.items():
                for a,b in intervals:
                    expected = sorted(t for m,k,t in gold if m==match and k==kind and a<=t<=b)
                    actual = sorted(t for m,k,t in pred if m==match and k==kind and a<=t<=b)
                    # Ordered earliest-feasible matching, one prediction per gold event.
                    # Match count is maximized for equal tolerance, not timing-error optimized.
                    i=j=0
                    while i<len(expected) and j<len(actual):
                        g,p = expected[i],actual[j]
                        if p < g-tolerance:
                            extra.append({"match":match,"t":p}); j+=1
                        elif g < p-tolerance:
                            missing.append({"match":match,"t":g}); i+=1
                        else:
                            matches.append({"match":match,"expected":g,"actual":p,"error_ms":round((p-g)*1000,3)})
                            i+=1; j+=1
                    missing.extend({"match":match,"t":g} for g in expected[i:])
                    extra.extend({"match":match,"t":p} for p in actual[j:])
            result[kind] = {"tp":len(matches),"fn":len(missing),"fp":len(extra),
                            "matches":matches,"missed":missing,"extra":extra,
                            "mean_absolute_error_ms":sum(abs(m["error_ms"]) for m in matches)/len(matches) if matches else None}
        report["results"][mode] = result
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("session",type=Path)
    p.add_argument("labels",type=Path)
    p.add_argument("--tolerance",type=float,default=1.)
    a=p.parse_args()
    status = None
    if a.session.suffix.lower()==".zip":
        with zipfile.ZipFile(a.session) as z:
            names=[n for n in z.namelist() if n.endswith(".jsonl")]
            if len(names)!=1 or z.getinfo(names[0]).file_size>21_000_000:
                raise ValueError("invalid session archive")
            raw=z.read(names[0]).decode("utf8")
            status_names=[n for n in z.namelist() if n.endswith(".json")]
            if len(status_names)!=1 or z.getinfo(status_names[0]).file_size>100_000:
                raise ValueError("invalid session status")
            status=json.loads(z.read(status_names[0]))
    else:
        raw=a.session.read_text(encoding="utf8")
    rows=[json.loads(s) for s in raw.splitlines() if s.strip()]
    truth=json.loads(a.labels.read_text(encoding="utf-8-sig"))
    report=evaluate(rows,truth,a.tolerance)
    report["session_status"]=status
    report["quality_warning"] = (None if status and status.get("session")==report["session"]
        and status.get("worker_joined") and status.get("rows")
        and not any(status.get(k) for k in ("errors","transition_drops","input_journal_drops",
                                            "input_faults","hook_failure","worker_failure"))
        else "missing or incomplete capture status; not suitable for promotion")
    print(json.dumps(report,indent=2,allow_nan=False))


if __name__=="__main__":
    main()
