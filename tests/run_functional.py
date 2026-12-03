#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Functional tests against the deployed directory service.

Usage: run_functional.py [--rounds N]
Writes functional.json into the results directory and prints one line per check.

Lookup reads only the local replica, so a lookup on its own may answer with the
fallback region for a moment after a registration elsewhere. What must always
hold is the app-level outcome: a login with the single re-lookup succeeds.
"""
import argparse
import collections
import json
import random
import statistics
import threading
import time
import uuid

from app_sim import App
from backend_sim import Crash, RegionBackend
from client import FN_DIRECTORY, FN_LOOKUP, REGIONS, RESULTS, internal, invoke, lookup, lookup_global

RUN = uuid.uuid4().hex[:8]
_seq = 0
results = []


def new_email(tag):
    global _seq
    _seq += 1
    return f"{tag}-{RUN}-{_seq}@gad-poc.example"


def check(test, name, passed, detail=None):
    results.append({"test": test, "name": name, "passed": bool(passed), "detail": detail})
    print(("PASS" if passed else "FAIL"), test, "-", name, "" if detail is None else f"| {detail}")


def resolve(region, email, claim_id=None):
    return internal(region, "resolve", email, claim_id)[1]["data"]


def cleanup(region, email, claim_id):
    internal(region, "begin-delete", email, claim_id)
    internal(region, "release", email, claim_id)


def parallel(calls):
    """Run callables at the same instant; return their results in order."""
    out = [None] * len(calls)
    gate = threading.Barrier(len(calls))

    def run(i):
        gate.wait()
        out[i] = calls[i]()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


# ---------------------------------------------------------------- T1 uniqueness
def t1_uniqueness(rounds):
    # Requests leave from one machine, so align their arrival: delay the send to
    # nearer Regions by half the difference in round-trip time, plus a little jitter.
    rtt = {}
    for r in REGIONS:
        for _ in range(3):
            internal(r, "resolve", new_email("warm"))
        rtt[r] = statistics.median(internal(r, "resolve", new_email("warm"))[2] for _ in range(7))
    slowest = max(rtt.values())

    def claim_after(region, email, claim_id, delay):
        def run():
            time.sleep(delay)
            return internal(region, "claim", email, claim_id)[1]
        return run

    winners = collections.Counter()
    bad_rounds, conflict_rounds, exhausted = [], 0, 0
    for i in range(rounds):
        email = new_email("race")
        claims = {r: uuid.uuid4().hex for r in REGIONS}
        # Half the rounds aim for simultaneous arrival, half give a random Region a head start.
        spread = 0.012 if i % 2 == 0 else 0.15
        calls = [claim_after(r, email, claims[r],
                             max(0.0, (slowest - rtt[r]) / 2000 + random.uniform(-spread, spread)))
                 for r in REGIONS]
        bodies = dict(zip(REGIONS, parallel(calls)))
        won = [r for r in REGIONS if bodies[r]["code"] == 0]
        if any(b["data"] and b["data"]["debug"]["timing"]["conflict_retries"] for b in bodies.values()):
            conflict_rounds += 1
        exhausted += sum(1 for b in bodies.values() if b["code"] == 5031)
        ok = len(won) == 1
        if ok:
            # Every Region must agree on the winner.
            views = [resolve(r, email, claims[won[0]]) for r in REGIONS]
            ok = all(v["found"] and v["home_region"] == won[0] and v["claim_match"] for v in views)
            winners[won[0]] += 1
            cleanup(won[0], email, claims[won[0]])
        if not ok:
            bad_rounds.append({"round": i, "codes": {r: bodies[r]["code"] for r in REGIONS}})
    check("T1", f"three Regions claim the same email over HTTPS, {rounds} rounds: exactly one wins each round",
          not bad_rounds,
          {"winners": dict(winners), "rounds_with_write_conflict_retry": conflict_rounds,
           "retry_exhausted": exhausted, "bad_rounds": bad_rounds, "rtt_ms": rtt})

    t1_synchronized(rounds)

    bad = []
    for r in REGIONS:
        email = new_email("same")
        claims = [uuid.uuid4().hex for _ in range(10)]
        bodies = parallel([lambda c=c: internal(r, "claim", email, c)[1] for c in claims])
        won = [c for c, b in zip(claims, bodies) if b["code"] == 0]
        if len(won) != 1:
            bad.append({r: [b["code"] for b in bodies]})
        for c in won:
            cleanup(r, email, c)
    check("T1", "ten simultaneous claims inside one Region: exactly one wins", not bad, bad or None)

    r = REGIONS[0]
    email, claim = new_email("idem"), uuid.uuid4().hex
    first = internal(r, "claim", email, claim)[1]
    again = internal(r, "claim", email, claim)[1]
    other = internal(r, "claim", email, uuid.uuid4().hex)[1]
    check("T1", "repeating a claim with the same claim_id succeeds; a different claim_id is rejected",
          first["code"] == 0 and again["code"] == 0 and again["data"]["repeat"] and other["code"] == 4091)
    cleanup(r, email, claim)


def t1_synchronized(rounds):
    """Each Region's function starts its conditional write at the same agreed millisecond."""
    for r in REGIONS:  # warm the functions so they are waiting when the instant arrives
        for _ in range(2):
            invoke(r, FN_DIRECTORY, {"op": "resolve", "email": new_email("warm")})
    winners = collections.Counter()
    bad_rounds, conflict_rounds, tight, exhausted, starts_spread = [], 0, 0, 0, []
    for i in range(rounds):
        email = new_email("sync")
        claims = {r: uuid.uuid4().hex for r in REGIONS}
        fire = int(time.time() * 1000) + 1500
        skew = {r: random.randint(-40, 40) if i % 2 else 0 for r in REGIONS}
        bodies = dict(zip(REGIONS, parallel([
            lambda r=r: invoke(r, FN_DIRECTORY, {"op": "claim", "email": email, "claim_id": claims[r],
                                                    "_fire_at_ms": fire + skew[r]})
            for r in REGIONS])))
        timing = {r: bodies[r]["data"]["debug"]["timing"] for r in REGIONS}
        starts = [timing[r]["started_at_ms"] for r in REGIONS]
        starts_spread.append(max(starts) - min(starts))
        tight += max(starts) - min(starts) <= 10
        conflict_rounds += any(t["conflict_retries"] for t in timing.values())
        exhausted += sum(1 for b in bodies.values() if b["code"] == 5031)
        won = [r for r in REGIONS if bodies[r]["code"] == 0]
        ok = len(won) == 1
        if ok:
            views = [resolve(r, email, claims[won[0]]) for r in REGIONS]
            ok = all(v["found"] and v["home_region"] == won[0] and v["claim_match"] for v in views)
            winners[won[0]] += 1
            cleanup(won[0], email, claims[won[0]])
        if not ok:
            bad_rounds.append({"round": i, "codes": {r: bodies[r]["code"] for r in REGIONS}, "starts": starts})
    check("T1", f"three Regions start the conditional write at the same instant, {rounds} rounds: "
                "exactly one wins each round",
          not bad_rounds,
          {"winners": dict(winners), "rounds_started_within_10ms": tight,
           "rounds_with_write_conflict_retry": conflict_rounds, "retry_exhausted": exhausted,
           "median_start_spread_ms": statistics.median(starts_spread), "bad_rounds": bad_rounds})


# ---------------------------------------------------------------- T2 login after registration
def t2_login_after_registration(backends, n=20):
    """Register, then log in at once from a device behind each of the three entry Regions."""
    first_answer = collections.Counter()
    failures, retries = [], 0
    for i in range(n):
        home = REGIONS[i % len(REGIONS)]
        email = new_email("reg")
        backends[home].register(email)
        for flow in parallel([lambda r=r: App(backends, r).login(email) for r in REGIONS]):
            first_answer["right" if flow["trace"][0][2] == home else "wrong"] += 1
            retries += flow["retried"]
            if not flow["ok"] or flow["region"] != home:
                failures.append(flow)
        backends[home].delete_account(email)
    check("T2", f"{n} registrations, then login at once from all three entry Regions: every login succeeds",
          not failures, {"first_lookup": dict(first_answer), "logins_that_needed_the_retry": retries,
                         "failures": failures})


def t2_login_races_claim(backends, rounds=60):
    """Start a login in the other Regions while the email is still being claimed.

    The first lookup is fired inside the Region at a chosen instant around the moment the
    claim returns, which is when a local replica is most likely to be behind. The lookup
    alone may be wrong; the login, with its one re-lookup, must still succeed.
    """
    stats = collections.Counter()
    failures = []
    for i in range(rounds):
        home = REGIONS[i % 3]
        others = [r for r in REGIONS if r != home]
        email, claim = new_email("lr"), uuid.uuid4().hex
        fire = int(time.time() * 1000) + 1500
        account_ready = threading.Event()
        claim_done = {}

        def register():
            body = invoke(home, FN_DIRECTORY, {"op": "claim", "email": email, "claim_id": claim,
                                                  "_fire_at_ms": fire})
            claim_done["at"] = body["data"]["debug"]["timing"]["done_at_ms"]
            backends[home]._create_account(email, claim)
            account_ready.set()

        def device(region, at):
            def run():
                first = invoke(region, FN_LOOKUP, {"email": email, "_fire_at_ms": at})["data"]
                if not account_ready.wait(30):
                    raise RuntimeError("claim did not finish")
                flow = App(backends, region).login(email, first_lookup=first["home_region"])
                return first["debug"], flow
            return run

        out = parallel([register] + [device(r, fire + random.randint(60, 320)) for r in others])
        for dbg, flow in out[1:]:
            when = "after_claim_returned" if dbg["started_at_ms"] >= claim_done["at"] + 5 else "during_claim"
            stats[f"first_lookup:{when}:{dbg['path']}"] += 1
            stats["login_needed_retry"] += flow["retried"]
            if not flow["ok"] or flow["region"] != home:
                failures.append({"email": email, "debug": dbg, "flow": flow})
        cleanup(home, email, claim)
        backends[home]._delete_data(email)
    after = sum(v for k, v in stats.items() if k.startswith("first_lookup:after_claim_returned"))
    behind = stats.get("first_lookup:after_claim_returned:miss", 0)
    check("T2", f"{rounds * 2} logins started while the email is being claimed in another Region: "
                "every login succeeds",
          not failures, {"outcomes": dict(sorted(stats.items())),
                         "lookups_after_claim_returned": after,
                         "of_which_replica_was_behind": behind, "failures": failures})


# ---------------------------------------------------------------- T3 crash recovery
def t3_crash_recovery(backends):
    a, b = backends[REGIONS[0]], backends[REGIONS[1]]

    email = new_email("crash1")
    try:
        a.register(email, crash="after_claim")
    except Crash:
        pass
    blocked = b.register(email)
    state = resolve(b.region, email)
    actions = a.reconcile()
    after = resolve(b.region, email)
    retry = b.register(email)
    check("T3", "crash after claim, before the account exists: email is blocked, reconcile releases it, "
                "then another Region can register it",
          blocked == {"ok": False, "reason": "EMAIL_TAKEN"} and state.get("status") == "PENDING"
          and [x[0] for x in actions] == ["abort"] and not after["found"] and retry["ok"],
          {"before": state, "reconcile": actions, "after": after})
    b.delete_account(email)

    email = new_email("crash2")
    try:
        a.register(email, crash="after_account")
    except Crash:
        pass
    state = resolve(a.region, email)
    flows = [App(backends, r).login(email) for r in REGIONS]
    can_login = all(f["ok"] and f["region"] == a.region for f in flows)
    actions = a.reconcile()
    after = resolve(a.region, email)
    check("T3", "crash after the account exists, before activate: user can already log in, "
                "reconcile turns the record ACTIVE",
          state.get("status") == "PENDING" and can_login
          and [x[0] for x in actions] == ["activate"] and after.get("status") == "ACTIVE",
          {"before": state["status"], "after": after.get("status")})
    a.delete_account(email)


# ---------------------------------------------------------------- T4 deregistration
def t4_deregistration(backends):
    a, b, c = (backends[r] for r in REGIONS)
    email = new_email("del")
    a.register(email)

    failed = a.delete_account(email, data_delete_fails=True)
    state = resolve(c.region, email)
    blocked = [x.register(email) for x in (b, c)]
    login = a.login(email)
    still = a.reconcile(data_delete_fails=True)
    state2 = resolve(c.region, email)
    blocked2 = b.register(email)
    check("T4", "data deletion fails: record stays DELETING, login refused, no Region can register the email",
          failed["reason"] == "DATA_DELETE_FAILED" and state.get("status") == "DELETING"
          and all(x == {"ok": False, "reason": "EMAIL_TAKEN"} for x in blocked + [blocked2])
          and login == {"ok": False, "reason": "INVALID_CREDENTIALS"} and state2.get("status") == "DELETING",
          {"reconcile_while_failing": still})

    done = a.reconcile()
    gone = resolve(c.region, email)
    again = b.register(email)
    flows = [App(backends, r).login(email) for r in REGIONS]
    check("T4", "deletion completes: record removed, the email can register in another Region and log in there",
          not gone["found"] and again["ok"] and all(f["ok"] and f["region"] == b.region for f in flows),
          {"reconcile": done})
    b.delete_account(email)


# ---------------------------------------------------------------- T5 wrong region, stale memory
def t5_wrong_region(backends):
    a, b, c = backends[REGIONS[2]], backends[REGIONS[0]], backends[REGIONS[1]]
    email, deleting = new_email("wrong"), new_email("going")
    a.register(email)
    b.register(deleting)
    b.delete_account(deleting, data_delete_fails=True)   # stays in DELETING

    # A backend must give one and the same answer in every failing case.
    answers = [b.login(email),                # account lives in another Region
               b.login(new_email("nobody")),  # no such account anywhere
               b.login(deleting)]             # account is being deleted
    check("T5", "a backend answers identically for: account in another Region, unknown email, "
                "account being deleted",
          all(x == {"ok": False, "reason": "INVALID_CREDENTIALS"} for x in answers), answers)

    app = App(backends, c.region)
    app.remembered[email] = b.region          # stale memory of the wrong Region
    stale = app.login(email)
    again = app.login(email)                  # now remembered correctly: no lookup at all
    ghost = App(backends, c.region).login(new_email("nobody"))
    check("T5", "an app that remembers the wrong Region recovers with one re-lookup; an unknown email "
                "fails after exactly one login attempt and one re-lookup",
          stale["ok"] and stale["region"] == a.region and stale["retried"]
          and [t[0] for t in again["trace"]] == ["login"] and again["ok"]
          and not ghost["ok"] and [t[0] for t in ghost["trace"]] == ["lookup", "login", "lookup"],
          {"stale": stale["trace"], "unknown": ghost["trace"]})

    # Deleted, then registered again in a different Region: the old memory must not get in the way.
    a.delete_account(email)
    c.register(email)
    moved = app.login(email)
    check("T5", "account deleted and registered again in another Region: an app that remembers the "
                "old Region still logs in",
          moved["ok"] and moved["region"] == c.region, moved["trace"])
    c.delete_account(email)
    b.reconcile()


# ---------------------------------------------------------------- T6 tampering across Regions
def t6_cross_region_protection(backends):
    a = backends[REGIONS[1]]
    email = new_email("guard")
    claim = a.register(email)["claim_id"]
    codes = {}
    for other in (REGIONS[0], REGIONS[2]):
        for op in ("activate", "abort", "begin-delete", "release"):
            codes[f"{other}:{op}"] = internal(other, op, email, claim)[1]["code"]
    wrong_claim = {op: internal(a.region, op, email, uuid.uuid4().hex)[1]["code"]
                   for op in ("activate", "abort", "begin-delete", "release")}
    state = resolve(a.region, email, claim)
    check("T6", "other Regions cannot change a record even with the right claim_id; "
                "a wrong claim_id cannot change it from the home Region either",
          all(v == 4092 for v in codes.values()) and all(v == 4092 for v in wrong_claim.values())
          and state["status"] == "ACTIVE" and state["claim_match"],
          {"other_regions": codes, "wrong_claim_id": wrong_claim})
    a.delete_account(email)


# ---------------------------------------------------------------- T7 access control and input checks
def t7_access_and_validation():
    r = REGIONS[0]
    unsigned = internal(r, "resolve", new_email("anon"), signed=False)[0]
    check("T7", "internal interface without IAM signature is refused (HTTP 403)", unsigned == 403, unsigned)
    bad = [lookup(r, e)[0] for e in ("", "not-an-email", "a@b", "x" * 300 + "@e.example")]
    check("T7", "lookup rejects malformed emails (HTTP 400)", all(s == 400 for s in bad), bad)
    email, claim = new_email("Case"), uuid.uuid4().hex
    internal(r, "claim", email, claim)
    variants = [email.upper(), "  " + email + " ", email.replace("gad-poc", "GAD-POC")]
    same = [resolve(r, v, claim).get("claim_match") for v in variants]
    check("T7", "upper/lower case and surrounding spaces map to the same email", all(same), same)
    cleanup(r, email, claim)


# ---------------------------------------------------------------- T8 unknown emails
def t8_unknown_email(n=300):
    spread = collections.Counter()
    inconsistent = 0
    for i in range(n):
        email = new_email("ghost")
        if i < 40:  # ask all three Regions for the first batch
            got = {lookup(r, email)[1]["data"]["home_region"] for r in REGIONS}
            inconsistent += len(got) != 1
            spread[got.pop()] += 1
        else:
            spread[lookup(REGIONS[i % 3], email)[1]["data"]["home_region"]] += 1
    known = new_email("known")
    claim = uuid.uuid4().hex
    internal(REGIONS[0], "claim", known, claim)
    time.sleep(2)  # the public entry reads whichever replica is nearest; let it receive the record
    s1, b1 = lookup_global(known)[:2]
    s2, b2 = lookup_global(new_email("ghost"))[:2]
    cleanup(REGIONS[0], known, claim)
    same_shape = s1 == s2 == 200 and set(b1) == set(b2) and set(b1["data"]) == set(b2["data"]) == {"home_region"}
    check("T8", f"{n} unregistered emails: all three Regions give the same answer for an email, "
                "and the reply has the same shape as for a registered one",
          inconsistent == 0 and same_shape and set(spread) <= set(REGIONS), {"spread": dict(spread)})


# ---------------------------------------------------------------- T9 change email
def t9_change_email(backends):
    a, b = backends[REGIONS[0]], backends[REGIONS[1]]
    old, new, taken = new_email("old"), new_email("new"), new_email("taken")
    a.register(old)
    b.register(taken)
    refused = a.change_email(old, taken)
    moved = a.change_email(old, new)
    views = (resolve(b.region, old), resolve(b.region, new))
    reuse = b.register(old)
    check("T9", "change email: a taken address is refused; the new one becomes ACTIVE in the same home "
                "Region and the old one is free again",
          refused["reason"] == "EMAIL_TAKEN" and moved["ok"] and not views[0]["found"]
          and views[1].get("status") == "ACTIVE" and views[1]["home_region"] == a.region and reuse["ok"])
    a.delete_account(new)
    b.delete_account(taken)
    b.delete_account(old)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=100)
    args = ap.parse_args()
    backends = {r: RegionBackend(r) for r in REGIONS}
    started = time.time()
    t1_uniqueness(args.rounds)
    t2_login_after_registration(backends)
    t2_login_races_claim(backends)
    t3_crash_recovery(backends)
    t4_deregistration(backends)
    t5_wrong_region(backends)
    t6_cross_region_protection(backends)
    t7_access_and_validation()
    t8_unknown_email()
    t9_change_email(backends)
    leftovers = {r: b.open_tasks() for r, b in backends.items() if b.open_tasks()}
    check("END", "no unfinished tasks left in any simulated backend", not leftovers, leftovers or None)
    out = RESULTS / "functional.json"
    out.write_text(json.dumps({"run": RUN, "seconds": round(time.time() - started), "results": results},
                              indent=1, ensure_ascii=False))
    failed = [r for r in results if not r["passed"]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed -> {out}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
