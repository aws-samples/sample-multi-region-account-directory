#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Check the rate limit on the public entry (the WAF attached to CloudFront).

Usage: waf_test.py [--seconds N] [--rps N]

Sends lookups for different unknown emails through the public entry at a steady
rate from this machine and records when WAF starts answering 403. Then checks that
a Region's IAM-protected internal interface is still reachable. Writes waf.json
into the results directory.
"""
import argparse
import collections
import json
import threading
import time
import uuid

from client import REGIONS, RESULTS, internal, lookup_global

RUN = uuid.uuid4().hex[:8]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=150)
    ap.add_argument("--rps", type=int, default=8)
    args = ap.parse_args()

    buckets = collections.defaultdict(collections.Counter)
    lock = threading.Lock()
    t0 = time.time()
    stop = t0 + args.seconds

    def worker(n):
        i = 0
        while time.time() < stop:
            tick = time.time()
            status = lookup_global(f"waf-{RUN}-{n}-{i}@example.com")[0]
            with lock:
                buckets[int(tick - t0) // 10 * 10][status] += 1
            i += 1
            time.sleep(max(0.0, 1.0 - (time.time() - tick)))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(args.rps)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    timeline = [{"t": k, **{str(s): c for s, c in sorted(v.items())}} for k, v in sorted(buckets.items())]
    first_block = next((row["t"] for row in timeline if "403" in row), None)
    internal_status = internal(REGIONS[0], "resolve", f"waf-{RUN}@example.com")[0]
    result = {"entry": "cloudfront", "rps": args.rps, "seconds": args.seconds, "timeline": timeline,
              "first_403_at_second": first_block, "internal_interface_status_while_blocked": internal_status}
    for row in timeline:
        print(row)
    print("first 403 at", first_block, "s; internal interface:", internal_status)
    (RESULTS / "waf.json").write_text(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
