#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Import of accounts that existed before the directory was deployed.

Each Region's backend already holds accounts that never went through the directory.
The import walks them Region by Region: store a new claim_id with the account, claim
the email, activate it. An email that is already in the directory (409) is left
untouched and reported together with the Region that holds it. The three Regions run
their imports at the same time, and the import can be run again at any point.

Usage: import_test.py [--per-region N]
Writes import.json into the results directory.
"""
import argparse
import json
import statistics
import threading
import time
import uuid

from backend_sim import RegionBackend
from client import REGIONS, RESULTS, internal, lookup_global

RUN = uuid.uuid4().hex[:8]
results = []


def check(name, passed, detail=None):
    results.append({"name": name, "passed": bool(passed), "detail": detail})
    print("PASS" if passed else "FAIL", "-", name, "" if detail is None else f"| {detail}")


def seed(backend, email):
    """An account as it exists before the import: no claim_id, nothing in the directory."""
    backend._x("INSERT INTO account VALUES (?, NULL, 'ACTIVE')", (email,))


def import_region(backend, stop_after_claim=()):
    """The import job of one Region. Returns what it did, per account."""
    report = {"imported": [], "already_imported": [], "conflicts": [], "errors": [], "ms": []}
    rows = backend._x("SELECT email, claim_id FROM account WHERE state='ACTIVE' ORDER BY email").fetchall()
    for email, claim_id in rows:
        t0 = time.perf_counter()
        if claim_id is None:
            # Stored before the claim, so that a run interrupted after the claim finds
            # its own record again instead of reporting it as taken.
            claim_id = uuid.uuid4().hex
            backend._x("UPDATE account SET claim_id=? WHERE email=?", (claim_id, email))
        body = backend._call("claim", email, claim_id)
        if body["code"] == 4091:
            holder = backend._call("resolve", email, claim_id)["data"]
            report["conflicts"].append({"email": email, "held_by": holder.get("home_region"),
                                        "status": holder.get("status")})
            continue
        if body["code"] != 0:
            report["errors"].append({"email": email, "step": "claim", "message": body["message"]})
            continue
        if email in stop_after_claim:
            continue  # the job died here; the next run picks the account up again
        act = backend._call("activate", email, claim_id)
        if act["code"] != 0:
            report["errors"].append({"email": email, "step": "activate", "message": act["message"]})
            continue
        (report["already_imported"] if body["data"]["repeat"] else report["imported"]).append(email)
        report["ms"].append(round((time.perf_counter() - t0) * 1000, 1))
    return report


def import_all(backends, stop_after_claim=()):
    reports = {}

    def run(region):
        reports[region] = import_region(backends[region], stop_after_claim)

    threads = [threading.Thread(target=run, args=(r,)) for r in REGIONS]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return reports


def directory_state(emails):
    """Strong read of every record, taken in the first Region."""
    out = {}
    for email in emails:
        data = internal(REGIONS[0], "resolve", email)[1]["data"]
        out[email] = (data.get("home_region"), data.get("status")) if data["found"] else None
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-region", type=int, default=10)
    args = ap.parse_args()
    a, b, c = REGIONS
    backends = {r: RegionBackend(r) for r in REGIONS}

    # -- accounts that exist before the import ---------------------------------
    unique = {r: [f"imp-{RUN}-{r}-{i}@example.com" for i in range(args.per_region)] for r in REGIONS}
    dup_two = f"imp-{RUN}-dup2@example.com"            # same email in two Regions
    dup_three = f"imp-{RUN}-dup3@example.com"          # same email in all three
    case_upper, case_lower = f"Imp-{RUN}-Case@Example.com", f"imp-{RUN}-case@example.com"   # differ by case, two Regions
    twin_upper, twin_lower = f"Imp-{RUN}-Twin@example.com", f"imp-{RUN}-twin@example.com"   # differ by case, one Region
    half = f"imp-{RUN}-half@example.com"               # the first run stops after its claim
    for r in REGIONS:
        for email in unique[r]:
            seed(backends[r], email)
        seed(backends[r], dup_three)
    seed(backends[a], dup_two), seed(backends[b], dup_two)
    seed(backends[c], case_upper), seed(backends[a], case_lower)
    seed(backends[b], twin_upper), seed(backends[b], twin_lower)
    seed(backends[a], half)
    groups = {"dup2": [dup_two], "dup3": [dup_three], "case": [case_upper, case_lower], "twin": [twin_upper, twin_lower]}
    seeded = sum(len(backends[r]._x("SELECT email FROM account").fetchall()) for r in REGIONS)

    # -- first run, three Regions at once --------------------------------------
    t0 = time.perf_counter()
    first = import_all(backends, stop_after_claim={half})
    first_s = round(time.perf_counter() - t0, 1)
    errors = {r: first[r]["errors"] for r in REGIONS if first[r]["errors"]}
    check("first run finishes without errors", not errors, errors or {"accounts": seeded, "seconds": first_s})

    state = directory_state([e for r in REGIONS for e in unique[r]])
    wrong = {e: s for r in REGIONS for e in unique[r] if (s := state[e]) != (r, "ACTIVE")}
    check("every account with a unique email is ACTIVE in the directory under its own Region",
          not wrong and all(set(unique[r]) <= set(first[r]["imported"]) for r in REGIONS),
          wrong or {"accounts": sum(len(v) for v in unique.values())})

    winners = {}
    for name, emails in groups.items():
        won = [(r, e) for r in REGIONS for e in first[r]["imported"] if e in emails]
        lost = [(r, x["email"], x["held_by"]) for r in REGIONS for x in first[r]["conflicts"] if x["email"] in emails]
        winners[name] = {"imported_by": won, "reported": lost}
    holders_ok = all(len(w["imported_by"]) == 1 and all(held == w["imported_by"][0][0] for _, _, held in w["reported"])
                     for w in winners.values())
    counts_ok = (len(winners["dup2"]["reported"]) == 1 and len(winners["dup3"]["reported"]) == 2
                 and len(winners["case"]["reported"]) == 1 and len(winners["twin"]["reported"]) == 1)
    check("an email held by several accounts is imported for exactly one; the others are reported with the holding Region",
          holders_ok and counts_ok, winners)

    time.sleep(3)
    sample = [unique[r][0] for r in REGIONS] + [unique[r][-1] for r in REGIONS]
    answers = {}
    for email in sample:
        status, body, _, served = lookup_global(email)
        answers[email] = {"status": status, "home_region": body.get("data", {}).get("home_region"), "served_by": served}
    check("lookup through the public entry returns the home Region of imported accounts",
          all(answers[e]["status"] == 200 and answers[e]["home_region"] == r
              for r in REGIONS for e in (unique[r][0], unique[r][-1])), answers)

    half_state = directory_state([half])[half]
    check("the account whose import stopped after the claim is PENDING", half_state == (a, "PENDING"), half_state)

    # -- second run: nothing changes except the interrupted account --------------
    before = directory_state([e for r in REGIONS for e in unique[r]] + [dup_two, dup_three, case_lower, twin_lower])
    second = import_all(backends)
    after = directory_state(list(before))
    newly = {r: second[r]["imported"] for r in REGIONS if second[r]["imported"]}
    same_conflicts = all(sorted(x["email"] for x in first[r]["conflicts"]) == sorted(x["email"] for x in second[r]["conflicts"])
                         for r in REGIONS)
    check("a second run imports nothing new, reports the same conflicts and leaves the records unchanged",
          not newly and same_conflicts and before == after and not any(second[r]["errors"] for r in REGIONS),
          {"newly_imported": newly, "records_compared": len(before)})
    half_state = directory_state([half])[half]
    check("the second run completes the interrupted account", half_state == (a, "ACTIVE") and half in second[a]["already_imported"],
          half_state)

    # -- after the import the directory protects the imported emails ------------
    taken = backends[b].register(unique[a][0])
    check("registering an imported email in another Region is refused", taken == {"ok": False, "reason": "EMAIL_TAKEN"}, taken)

    # -- clean up ------------------------------------------------------------------
    left = []
    for r in REGIONS:
        for email, claim_id in backends[r]._x("SELECT email, claim_id FROM account").fetchall():
            if claim_id:
                internal(r, "begin-delete", email, claim_id)
                internal(r, "release", email, claim_id)
    for email, s in directory_state([e for r in REGIONS for e in unique[r]]
                                    + [dup_two, dup_three, case_lower, twin_lower, half]).items():
        if s is not None:
            left.append(email)
    check("clean-up leaves no test records in the directory", not left, left or None)

    ms = sorted(m for r in REGIONS for m in first[r]["ms"])
    summary = {
        "accounts_seeded": seeded, "regions": REGIONS,
        "imported_first_run": sum(len(first[r]["imported"]) for r in REGIONS),
        "conflicts_first_run": sum(len(first[r]["conflicts"]) for r in REGIONS),
        "first_run_seconds": first_s,
        "per_account_ms": {"p50": statistics.median(ms), "p90": ms[int(len(ms) * 0.9)], "n": len(ms)},
    }
    print(summary)
    (RESULTS / "import.json").write_text(json.dumps(
        {"run": RUN, "summary": summary, "conflict_groups": winners, "results": results}, ensure_ascii=False, indent=1))
    print(f"{sum(r['passed'] for r in results)} passed, {sum(not r['passed'] for r in results)} failed")


if __name__ == "__main__":
    main()
