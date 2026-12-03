#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Measure directory latency inside each Region.

Usage: latency.py [--samples N]

Calls each Region's Lambdas directly and reads the timings the functions record
around their own DynamoDB and KMS calls. Those numbers are what the Region's
directory service spends per request; they exclude the client's network path.
Also records end-to-end time through the public entry from this machine, for
reference only (the entry picks the Region, so that figure is the same in every row).
Writes latency.json into the results directory.
"""
import argparse
import json
import statistics
import time
import uuid

from client import FN_DIRECTORY, FN_LOOKUP, REGIONS, RESULTS, invoke, lookup_global

RUN = uuid.uuid4().hex[:8]


def pct(values, p):
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def summary(values):
    return {"n": len(values), "p50": pct(values, 50), "p90": pct(values, 90), "p99": pct(values, 99),
            "max": max(values), "mean": round(statistics.mean(values), 1)}


def directory(region, op, email, claim):
    body = invoke(region, FN_DIRECTORY, {"op": op, "email": email, "claim_id": claim})
    if body["code"] != 0:
        raise RuntimeError(f"{op} in {region}: {body}")
    return body["data"]["debug"]["timing"]


def measure(region, n):
    m = {k: [] for k in ("kms", "lookup_hit_read", "lookup_hit_total", "lookup_miss_read",
                         "lookup_miss_total", "claim_write",
                         "activate_write", "begin_delete_write", "release_write", "resolve_strong_read",
                         "register_two_writes", "https_lookup_hit_from_client",
                         "https_lookup_miss_from_client")}
    conflicts = 0
    # A long-lived account to look up; registered here, so it is on the local replica.
    known, known_claim = f"lat-known-{RUN}@gad-poc.example", uuid.uuid4().hex
    directory(region, "claim", known, known_claim)
    directory(region, "activate", known, known_claim)
    time.sleep(2)

    for i in range(n + 5):
        warm = i < 5  # first calls include cold start and connection setup
        email, claim = f"lat-{RUN}-{region}-{i}@gad-poc.example", uuid.uuid4().hex

        miss = invoke(region, FN_LOOKUP, {"email": email})["data"]["debug"]
        hit = invoke(region, FN_LOOKUP, {"email": known})["data"]["debug"]
        c = directory(region, "claim", email, claim)
        a = directory(region, "activate", email, claim)
        r = invoke(region, FN_DIRECTORY, {"op": "resolve", "email": email})["data"]["debug"]["timing"]
        d = directory(region, "begin-delete", email, claim)
        x = directory(region, "release", email, claim)
        h_hit = lookup_global(known)[2]
        h_miss = lookup_global(f"lat-ghost-{RUN}-{i}@example.com")[2]
        if warm:
            continue
        assert miss["path"] == "miss" and hit["path"] == "hit", (miss, hit)
        conflicts += sum(t["conflict_retries"] for t in (c, a, d, x))
        m["kms"].append(hit["timing"]["kms_ms"])
        m["lookup_hit_read"].append(hit["timing"]["read_ms"])
        m["lookup_hit_total"].append(hit["timing"]["total_ms"])
        m["lookup_miss_read"].append(miss["timing"]["read_ms"])
        m["lookup_miss_total"].append(miss["timing"]["total_ms"])
        m["claim_write"].append(c["write_ms"][-1])
        m["activate_write"].append(a["write_ms"][-1])
        m["begin_delete_write"].append(d["write_ms"][-1])
        m["release_write"].append(x["write_ms"][-1])
        m["resolve_strong_read"].append(r["strong_read_ms"])
        m["register_two_writes"].append(round(c["total_ms"] + a["total_ms"], 1))
        m["https_lookup_hit_from_client"].append(h_hit)
        m["https_lookup_miss_from_client"].append(h_miss)

    directory(region, "begin-delete", known, known_claim)
    directory(region, "release", known, known_claim)
    return {"metrics": {k: summary(v) for k, v in m.items()}, "conflict_retries": conflicts}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=150)
    args = ap.parse_args()
    out = {"run": RUN, "samples": args.samples, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "regions": {}}
    for r in REGIONS:
        t0 = time.time()
        out["regions"][r] = measure(r, args.samples)
        print(r, f"({round(time.time() - t0)}s)")
        for k, v in out["regions"][r]["metrics"].items():
            print(f"  {k:32s} p50 {v['p50']:7.1f}  p90 {v['p90']:7.1f}  p99 {v['p99']:7.1f}  max {v['max']:7.1f}")
    path = RESULTS / "latency.json"
    path.write_text(json.dumps(out, indent=1))
    print("->", path)


if __name__ == "__main__":
    main()
