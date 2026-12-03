#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Can response time tell a registered email from an unregistered one?

Usage: timing_probe.py [--samples N]

For each Region, looks up registered and unregistered emails in random order and
compares the two sets of timings: inside the function (direct invoke) and end to
end through the public entry from this machine (which always reaches the Region
nearest to it). Reports percentiles and the AUC, the chance
that a randomly picked unregistered lookup is slower than a randomly picked
registered one: 0.5 means the timings carry no information, 1.0 means they
separate the two perfectly. Writes timing.json into the results directory.
"""
import argparse
import json
import math
import random
import time
import uuid

from client import FN_DIRECTORY, FN_LOOKUP, REGIONS, RESULTS, invoke, lookup_global

RUN = uuid.uuid4().hex[:8]


def pct(values, p):
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def summary(values):
    return {"n": len(values), "p50": pct(values, 50), "p90": pct(values, 90), "p99": pct(values, 99),
            "max": max(values)}


def auc(registered, unregistered):
    """P(unregistered slower than registered), ties counted half."""
    ranked = sorted([(v, 0) for v in registered] + [(v, 1) for v in unregistered])
    rank_sum, i = 0.0, 0
    while i < len(ranked):
        j = i
        while j < len(ranked) and ranked[j][0] == ranked[i][0]:
            j += 1
        mid = (i + 1 + j) / 2  # average rank of the tied group
        rank_sum += mid * sum(1 for k in range(i, j) if ranked[k][1] == 1)
        i = j
    n0, n1 = len(registered), len(unregistered)
    return round((rank_sum - n1 * (n1 + 1) / 2) / (n0 * n1), 3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=200)
    args = ap.parse_args()
    n = args.samples

    accounts = []  # (email, claim, home)
    for home in REGIONS:
        for i in range(20):
            email, claim = f"tp-{RUN}-{home}-{i}@gad-poc.example", uuid.uuid4().hex
            for op in ("claim", "activate"):
                body = invoke(home, FN_DIRECTORY, {"op": op, "email": email, "claim_id": claim})
                assert body["code"] == 0, body
            accounts.append((email, claim, home))
    time.sleep(5)

    # With n samples per class, an AUC within this distance of 0.5 is what chance alone produces 95% of the time.
    noise = round(1.96 * math.sqrt((2 * n + 1) / (12 * n * n)), 3)
    out = {"run": RUN, "samples_per_class": n, "auc_noise_band_95": noise,
           "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "regions": {}}
    ghost = 0
    for region in REGIONS:
        for _ in range(5):  # warm up both paths
            invoke(region, FN_LOOKUP, {"email": accounts[0][0]})
            lookup_global(accounts[0][0])
        t = {"function": {"registered": [], "unregistered": []},
             "read_only": {"registered": [], "unregistered": []},
             "https": {"registered": [], "unregistered": []}}
        wrong = 0
        plan = ["registered"] * n + ["unregistered"] * n
        for channel in ("function", "https"):
            random.shuffle(plan)
            for kind in plan:
                if kind == "registered":
                    email, _, home = random.choice(accounts)
                else:
                    ghost += 1
                    email, home = f"tp-ghost-{RUN}-{ghost}@gad-poc.example", None
                if channel == "function":
                    data = invoke(region, FN_LOOKUP, {"email": email})["data"]
                    dbg = data["debug"]
                    assert dbg["path"] == ("hit" if home else "miss"), dbg
                    wrong += bool(home) and data["home_region"] != home
                    t["function"][kind].append(dbg["timing"]["total_ms"])
                    t["read_only"][kind].append(dbg["timing"]["read_ms"])
                else:
                    status, body, ms, _ = lookup_global(email)
                    assert status == 200, (status, body)
                    wrong += bool(home) and body["data"]["home_region"] != home
                    t["https"][kind].append(ms)
        out["regions"][region] = {
            ch: {"registered": summary(v["registered"]), "unregistered": summary(v["unregistered"]),
                 "auc": auc(v["registered"], v["unregistered"])} for ch, v in t.items()}
        out["regions"][region]["wrong_answers_for_registered"] = wrong
        print(region)
        for ch, v in out["regions"][region].items():
            if isinstance(v, dict):
                print(f"  {ch:10s} registered p50 {v['registered']['p50']:6.1f} p99 {v['registered']['p99']:6.1f} | "
                      f"unregistered p50 {v['unregistered']['p50']:6.1f} p99 {v['unregistered']['p99']:6.1f} | "
                      f"AUC {v['auc']}")

    for email, claim, home in accounts:
        invoke(home, FN_DIRECTORY, {"op": "begin-delete", "email": email, "claim_id": claim})
        invoke(home, FN_DIRECTORY, {"op": "release", "email": email, "claim_id": claim})
    (RESULTS / "timing.json").write_text(json.dumps(out, indent=1))
    print("noise band ±", noise, "->", RESULTS / "timing.json")


if __name__ == "__main__":
    main()
