#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Checks on the public entry and on what is reachable without it.

Usage: edge_test.py
Writes edge.json into the results directory.
"""
import collections
import json
import urllib.parse
import uuid

import requests

from client import OUT, REGIONS, RESULTS, internal, lookup_global

RUN = uuid.uuid4().hex[:8]
results = []


def check(name, passed, detail=None):
    results.append({"name": name, "passed": bool(passed), "detail": detail})
    print("PASS" if passed else "FAIL", "-", name, "" if detail is None else f"| {detail}")


def main():
    email = f"edge-{RUN}@example.com"
    header = {"x-lookup-email": urllib.parse.quote(email)}

    # 1. The regional function URLs answer nobody but the distribution.
    direct = {r: requests.get(OUT["regions"][r]["lookup_function_url"] + "/api/v1/account/lookup",
                              headers=header, timeout=20).status_code for r in REGIONS}
    check("regional lookup function URL refuses an unsigned request (403)",
          all(s == 403 for s in direct.values()), direct)

    # 2. The regional API has no anonymous route.
    api = {}
    for r in REGIONS:
        base = OUT["regions"][r]["api"]
        api[r] = [requests.post(base + "/api/v1/account/lookup", json={"email": email}, timeout=20).status_code,
                  requests.get(base + "/api/v1/account/lookup", headers=header, timeout=20).status_code,
                  internal(r, "resolve", email, signed=False)[0]]
    check("regional API refuses every unsigned request (403)",
          all(s == 403 for v in api.values() for s in v), api)
    signed = {r: internal(r, "resolve", email)[0] for r in REGIONS}
    check("regional API accepts IAM-signed internal calls (200)", all(s == 200 for s in signed.values()), signed)

    # 3. The public entry lets exactly one request shape through.
    status, body, ms, served = lookup_global(email)
    check("lookup through the public entry succeeds and names the serving Region",
          status == 200 and set(body["data"]) == {"home_region"} and served in REGIONS,
          {"status": status, "served_region": served, "ms": ms})
    shapes = {
        "POST lookup path": lookup_global(email, method="POST")[0],
        "HEAD lookup path": lookup_global(email, method="HEAD")[0],
        "GET other path": lookup_global(email, path="/api/v1/other")[0],
        "GET internal route": lookup_global(email, path="/internal/v1/directory/resolve")[0],
        "GET root": lookup_global(email, path="/")[0],
    }
    check("public entry refuses every other method and path (403)", all(s == 403 for s in shapes.values()), shapes)
    bad = {"no email header": lookup_global(None)[0], "malformed email": lookup_global("not-an-email")[0]}
    check("public entry answers 400 to a missing or malformed email", all(s == 400 for s in bad.values()), bad)
    # A local part with two CJK characters, written as escapes to keep this file ASCII.
    intl = lookup_global(f"\u7528\u6237-{RUN}@example.com")
    check("non-ASCII email, percent-encoded in the header, is accepted", intl[0] == 200, intl[0])

    # 4. Which Region serves this machine.
    served = collections.Counter(lookup_global(f"edge-{RUN}-{i}@example.com")[3] for i in range(20))
    check("requests from this machine are served by one Region", len(served) == 1, dict(served))

    (RESULTS / "edge.json").write_text(json.dumps({"run": RUN, "results": results}, indent=1, ensure_ascii=False))
    failed = [r for r in results if not r["passed"]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
