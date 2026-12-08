#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Isolate the Region that serves this machine and watch the public entry fail over.

Usage: failover_test.py [--minutes N] [--scheduled-probe] [--interval SECONDS]

Finds the Region that answers lookups through CloudFront from here, isolates that
Region's directory replica with AWS FIS, and every few seconds: registers a new
account in a healthy Region, looks it up through the public entry, and records which
Region answered and whether the answer was right. Also probes the isolated Region
directly. Writes failover.json into the results directory.

Needs the role <prefix>-fis-role: deploy with ./deploy.sh --fault-injection-role first.

By default each round first asks the isolated Region directly and makes it run its
health probe at once, so the entry lookups of that round see a Region that already
knows whether it is cut off. With --scheduled-probe nothing is forced and the entry
lookups come first: the run then also shows what clients get between the moment the
replica is cut off and the lookup function's next scheduled probe.
"""
import argparse
import json
import time
import uuid

import boto3

from client import FN_DIRECTORY, OUT, PREFIX, PROJECT_TAG, REGIONS, RESULTS, invoke, lookup, lookup_global

RUN = uuid.uuid4().hex[:8]
ACCOUNT = boto3.client("sts").get_caller_identity()["Account"]


def directory(region, op, email, claim):
    try:
        return invoke(region, FN_DIRECTORY, {"op": op, "email": email, "claim_id": claim})["code"] == 0
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=int, default=8)
    ap.add_argument("--scheduled-probe", action="store_true",
                    help="do not force a health probe; look up through the entry before asking the Region directly")
    ap.add_argument("--interval", type=float, default=4.0, help="pause between rounds, in seconds")
    args = ap.parse_args()
    probe_options = {} if args.scheduled_probe else {"_probe_now": True}

    served = {lookup_global(f"fo-warm-{RUN}-{i}@example.com")[3] for i in range(10)}
    assert len(served) == 1, f"the public entry is served by several Regions from here: {served}"
    target = served.pop()
    healthy = next(r for r in REGIONS if r != target)
    fis = boto3.client("fis", region_name=target)
    print("serving Region (to be isolated):", target, "| new accounts are registered in:", healthy)

    template = fis.create_experiment_template(
        clientToken=uuid.uuid4().hex,
        description=f"{PROJECT_TAG}: isolate the directory replica in {target}",
        roleArn=f"arn:aws:iam::{ACCOUNT}:role/{PREFIX}-fis-role",
        stopConditions=[{"source": "none"}],
        targets={"table": {"resourceType": "aws:dynamodb:global-table", "selectionMode": "ALL",
                           "resourceArns": [f"arn:aws:dynamodb:{target}:{ACCOUNT}:table/{OUT['table']}"]}},
        actions={"pause": {"actionId": "aws:dynamodb:global-table-pause-replication",
                           "parameters": {"duration": f"PT{args.minutes}M"},
                           "targets": {"Tables": "table"}}},
        tags={"Project": PROJECT_TAG},
    )["experimentTemplate"]["id"]
    exp = fis.start_experiment(clientToken=uuid.uuid4().hex, experimentTemplateId=template,
                               tags={"Project": PROJECT_TAG})["experiment"]["id"]

    timeline, accounts, t0, tick, settled = [], [], time.time(), 0, 0
    while True:
        state = fis.get_experiment(id=exp)["experiment"]["state"]["status"]
        email, claim = f"fo-{RUN}-{tick}@example.com", uuid.uuid4().hex
        created = directory(healthy, "claim", email, claim) and directory(healthy, "activate", email, claim)
        if created:
            accounts.append((email, claim))
            time.sleep(1.0)
        row = {"t": round(time.time() - t0), "experiment": state}
        samples = None
        if args.scheduled_probe:  # what a client sees, before this script touches the Region itself
            samples = [lookup_global(email) for _ in range(3)] if created else []
        # What the isolated Region itself says, asked directly (by default forcing a fresh health probe).
        try:
            row["target_direct_status"] = lookup(target, email, **probe_options)[0]
        except Exception as e:
            row["target_direct_status"] = f"invoke error: {str(e)[:80]}"
        row["target_can_write"] = directory(target, "claim", f"fo-w-{RUN}-{tick}@example.com", claim)
        if row["target_can_write"]:
            accounts.append((f"fo-w-{RUN}-{tick}@example.com", claim, target))
        # What a client sees through the public entry.
        if samples is None:
            samples = [lookup_global(email) for _ in range(3)] if created else []
        row["entry_status"] = [s[0] for s in samples]
        row["entry_served_by"] = [s[3] for s in samples]
        row["entry_ms"] = [s[2] for s in samples]
        row["entry_right"] = [s[0] == 200 and s[1]["data"]["home_region"] == healthy for s in samples]
        timeline.append(row)
        print(row)
        tick += 1
        if state in ("completed", "stopped", "failed"):
            back = row["target_direct_status"] == 200 and set(row["entry_served_by"]) == {target}
            settled = settled + 1 if back else 0
            if settled >= 3 or time.time() - t0 > (args.minutes + 12) * 60:
                break
        time.sleep(args.interval)

    fault = [r for r in timeline if r["target_direct_status"] != 200]
    t_first = fault[0]["t"] if fault else None
    t_last = fault[-1]["t"] if fault else None
    window = [r for r in timeline if fault and t_first <= r["t"] <= t_last]
    entry = [(s, by, ok) for r in window for s, by, ok in zip(r["entry_status"], r["entry_served_by"], r["entry_right"])]
    summary = {
        "isolated_region": target, "healthy_region_for_new_accounts": healthy,
        "fault_window_s": [t_first, t_last], "probe_rounds_in_window": len(window),
        "entry_requests_in_window": len(entry),
        "entry_answered_200": sum(1 for s, _, _ in entry if s == 200),
        "entry_right_answers": sum(1 for _, _, ok in entry if ok),
        "entry_served_by_in_window": {k: sum(1 for _, by, _ in entry if by == k) for k in {by for _, by, _ in entry}},
        "entry_wrong_answers_served_by": sorted({str(by) for _, by, ok in entry if not ok}),
        "target_writes_ok_in_window": sum(1 for r in window if r["target_can_write"]),
    }
    # Over the whole run, not only the window in which the isolated Region answered 503.
    everything = [(r["t"], by, ok) for r in timeline for by, ok in zip(r["entry_served_by"], r["entry_right"])]
    summary["entry_requests_total"] = len(everything)
    summary["entry_wrong_total"] = sum(1 for _, _, ok in everything if not ok)
    summary["entry_wrong_at_s"] = [[t, str(by)] for t, by, ok in everything if not ok]
    summary["target_first_write_failure_s"] = next((r["t"] for r in timeline if not r["target_can_write"]), None)
    after = [r for r in timeline if fault and r["t"] > t_last]
    summary["back_on_isolated_region_after_s"] = next(
        (r["t"] - t_last for r in after if set(r["entry_served_by"]) == {target}), None)

    for a in accounts:
        region = a[2] if len(a) == 3 else healthy
        directory(region, "begin-delete", a[0], a[1])
        directory(region, "release", a[0], a[1])
    fis.delete_experiment_template(id=template)
    final = fis.get_experiment(id=exp)["experiment"]
    out = {"run": RUN, "minutes": args.minutes, "forced_probe": not args.scheduled_probe,
           "interval_s": args.interval, "experiment_state": final["state"], "summary": summary,
           "timeline": timeline}
    (RESULTS / "failover.json").write_text(json.dumps(out, indent=1, default=str))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
