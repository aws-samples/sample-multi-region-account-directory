#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Cost estimate from measured usage and AWS list prices.

Usage: cost_estimate.py [--samples N]

Measures, on the deployed service and in each Region, what one call uses: billed
Lambda duration and log bytes (from the REPORT line of each invocation), DynamoDB
request units (ReturnConsumedCapacity on calls made straight to the table), and
the size of a lookup response through the public entry. Reads list prices from
the public AWS price list. Writes cost.json: cost per million lookups, per
million directory calls, the fixed monthly cost, and three example volumes.

Free tiers are not deducted. Not included: the regional backends, log storage,
taxes and support plans.
"""
import argparse
import base64
import json
import re
import statistics
import time
import uuid

import boto3
import requests

from client import (FN_DIRECTORY, FN_HEARTBEAT, FN_LOOKUP, OUT, PREFIX, REGIONS, RESULTS, _lambda,
                    lookup_global)

RUN = uuid.uuid4().hex[:8]
TABLE = OUT.get("table", f"{PREFIX}-account-directory")
PRICE_URL = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/{}/current/{}index.json"
# CloudFront bills by the location of the edge that serves the viewer. The estimate
# uses the price class of the edges next to each directory Region.
EDGE_CLASS = {"us-west-2": "US", "eu-west-1": "EU", "ap-northeast-1": "JP"}
GIB = 2 ** 30
MINUTES_PER_MONTH = 730 * 60
EXAMPLES = [  # lookups, registrations, deregistrations per month
    (1_000_000, 100_000, 10_000),
    (10_000_000, 1_000_000, 100_000),
    (100_000_000, 10_000_000, 1_000_000),
]


# ------------------------------------------------------------------ prices
def price_list(service, region=None):
    d = requests.get(PRICE_URL.format(service, f"{region}/" if region else ""), timeout=120).json()
    rows = []
    for sku, product in d["products"].items():
        for term in d["terms"]["OnDemand"].get(sku, {}).values():
            for dim in term["priceDimensions"].values():
                rows.append((product["attributes"].get("usagetype", ""), float(dim.get("beginRange", 0) or 0),
                             float(dim["pricePerUnit"]["USD"])))
    return rows


def price(rows, pattern, begin=0.0):
    hits = sorted({p for usage, b, p in rows if re.search(pattern, usage) and b == begin})
    if len(hits) != 1:
        raise RuntimeError(f"{pattern}: expected one price, found {hits}")
    return hits[0]


def load_prices():
    cf, waf = price_list("AmazonCloudFront"), price_list("awswaf")
    prices = {"waf": {"web_acl_month": price(waf, r"^Global-WebACLV2$"), "rule_month": price(waf, r"^Global-RuleV2$"),
                      "request": price(waf, r"^Global-RequestV2-Tier1$")},
              "cloudfront_function_execution": price(cf, r"^Executions-CloudFrontFunctions$", 2_000_000),
              "regions": {}}
    for r in REGIONS:
        ddb, lam, api = price_list("AmazonDynamoDB", r), price_list("AWSLambda", r), price_list("AmazonApiGateway", r)
        kms, logs, edge = price_list("awskms", r), price_list("AmazonCloudWatch", r), EDGE_CLASS[r]
        prices["regions"][r] = {
            "ddb_replicated_write_unit": price(ddb, r"^[A-Z0-9]+-ReplWriteRequestUnits$"),
            "ddb_read_unit": price(ddb, r"^[A-Z0-9]+-ReadRequestUnits$"),
            "ddb_storage_gb_month": price(ddb, r"^[A-Z0-9]+-TimedStorage-ByteHrs$", 25),
            "lambda_request": price(lam, r"^[A-Z0-9]+-Request$"),
            "lambda_gb_second": price(lam, r"^[A-Z0-9]+-Lambda-GB-Second$"),
            "apigw_request": price(api, r"^[A-Z0-9]+-ApiGatewayRequest$"),
            "kms_request": price(kms, rf"^{r}-KMS-Requests$"),
            "kms_key_month": price(kms, rf"^{r}-KMS-Keys$"),
            "logs_ingest_gb": price(logs, r"^[A-Z0-9]+-DataProcessing-Bytes$"),
            "cloudfront_edge_class": edge,
            "cloudfront_https_request": price(cf, rf"^{edge}-Requests-Tier2-HTTPS$"),
            "cloudfront_transfer_gb": price(cf, rf"^{edge}-DataTransfer-Out-Bytes$"),
        }
    return prices


# ------------------------------------------------------------------ measurements
def invoke(region, fn, payload):
    """Invoke with the log tail; returns (body, billed_ms, log_bytes of this invocation)."""
    r = _lambda[region].invoke(FunctionName=fn, Payload=json.dumps(payload).encode(), LogType="Tail")
    out = json.loads(r["Payload"].read() or b"null")
    log = base64.b64decode(r["LogResult"]).decode()
    lines = [x for x in log.split("\n") if x.strip()]
    report = [x for x in lines if x.startswith("REPORT")][-1]
    start = max(i for i, x in enumerate(lines) if x.startswith("START"))
    # CloudWatch Logs counts each event's text plus 26 bytes of metadata.
    log_bytes = sum(len(x.encode()) + 1 + 26 for x in lines[start:])
    body = json.loads(out["body"]) if isinstance(out, dict) and "body" in out else out
    return body, float(re.search(r"Billed Duration: (\d+) ms", report).group(1)), log_bytes, "Init Duration" in report


def measure_region(region, n):
    m = {"lookup": [], "directory": [], "heartbeat": []}
    logs = {"lookup": [], "directory": [], "heartbeat": []}
    cold = 0

    def call(kind, fn, payload):
        nonlocal cold
        body, billed, log_bytes, is_cold = invoke(region, fn, payload)
        if is_cold:  # cold starts are counted but kept out of the average
            cold += 1
        else:
            m[kind].append(billed)
            logs[kind].append(log_bytes)
        return body

    for i in range(n):
        email, claim = f"cost-{RUN}-{region}-{i}@gad-poc.example", uuid.uuid4().hex
        call("lookup", FN_LOOKUP, {"email": email})
        for op in ("claim", "activate", "begin-delete", "release"):
            body = call("directory", FN_DIRECTORY, {"op": op, "email": email, "claim_id": claim})
            if body["code"] != 0:
                raise RuntimeError(f"{op} in {region}: {body}")
        call("lookup", FN_LOOKUP, {"email": f"cost-known-{RUN}@gad-poc.example"})
    for _ in range(5):
        call("heartbeat", FN_HEARTBEAT, {})

    # Request units, on calls made straight to the table with an item shaped like a directory record.
    ddb = boto3.client("dynamodb", region_name=region)
    now = str(int(time.time() * 1000))
    item = {"email_key": {"S": uuid.uuid4().hex * 2}, "home_region": {"S": region}, "status": {"S": "PENDING"},
            "claim_id": {"S": uuid.uuid4().hex}, "key_ver": {"N": "1"}, "created_at": {"N": now},
            "updated_at": {"N": now}}
    key = {"email_key": item["email_key"]}
    units = {}
    units["put"] = ddb.put_item(TableName=TABLE, Item=item, ConditionExpression="attribute_not_exists(email_key)",
                                ReturnConsumedCapacity="TOTAL")["ConsumedCapacity"]["CapacityUnits"]
    units["update"] = ddb.update_item(
        TableName=TABLE, Key=key, UpdateExpression="SET #s = :a", ConditionExpression="claim_id = :c",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":a": {"S": "ACTIVE"}, ":c": item["claim_id"]},
        ReturnConsumedCapacity="TOTAL")["ConsumedCapacity"]["CapacityUnits"]
    units["local_read"] = ddb.get_item(TableName=TABLE, Key=key, ConsistentRead=False,
                                       ReturnConsumedCapacity="TOTAL")["ConsumedCapacity"]["CapacityUnits"]
    units["strong_read"] = ddb.get_item(TableName=TABLE, Key=key, ConsistentRead=True,
                                        ReturnConsumedCapacity="TOTAL")["ConsumedCapacity"]["CapacityUnits"]
    units["delete"] = ddb.delete_item(TableName=TABLE, Key=key, ConditionExpression="claim_id = :c",
                                      ExpressionAttributeValues={":c": item["claim_id"]},
                                      ReturnConsumedCapacity="TOTAL")["ConsumedCapacity"]["CapacityUnits"]
    # Stored size: attribute names and values, plus the 100 bytes DynamoDB adds per item.
    item_bytes = sum(len(k) + len(next(iter(v.values()))) for k, v in item.items()) + 100

    memory = {fn: _lambda[region].get_function_configuration(FunctionName=fn)["MemorySize"]
              for fn in (FN_LOOKUP, FN_DIRECTORY, FN_HEARTBEAT)}
    mean = lambda v: round(statistics.mean(v), 1)
    return {"samples": {k: len(v) for k, v in m.items()}, "cold_starts_excluded": cold,
            "billed_ms": {k: mean(v) for k, v in m.items()}, "log_bytes": {k: mean(v) for k, v in logs.items()},
            "memory_mb": memory, "request_units": units, "item_bytes": item_bytes}


def measure_response():
    """Bytes CloudFront sends for one lookup: headers plus body."""
    sizes = []
    for _ in range(5):
        r = requests.get(OUT["lookup_url"] + "/api/v1/account/lookup",
                         headers={"x-lookup-email": "nobody%40example.com"}, timeout=20)
        r.raise_for_status()
        head = sum(len(k) + len(v) + 4 for k, v in r.headers.items()) + len("HTTP/1.1 200 OK\r\n\r\n")
        sizes.append(head + len(r.content))
    return round(statistics.mean(sizes))


# ------------------------------------------------------------------ the estimate
def estimate(prices, usage, response_bytes, waf_rules):
    million = 1_000_000
    out = {"per_million_lookups": {}, "per_million_directory_calls": {}}
    write_everywhere = sum(prices["regions"][r]["ddb_replicated_write_unit"] for r in REGIONS)  # one unit per replica

    def lambda_cost(p, u, fn, kind):
        return {"lambda_requests": p["lambda_request"] * million,
                "lambda_duration": u["memory_mb"][fn] / 1024 * u["billed_ms"][kind] / 1000 * p["lambda_gb_second"] * million,
                "logs": u["log_bytes"][kind] * million / GIB * p["logs_ingest_gb"]}

    for r in REGIONS:
        p, u = prices["regions"][r], usage[r]
        lookup = {"cloudfront_requests": p["cloudfront_https_request"] * million,
                  "cloudfront_transfer": response_bytes * million / GIB * p["cloudfront_transfer_gb"],
                  "cloudfront_function": prices["cloudfront_function_execution"] * million,
                  "waf_requests": prices["waf"]["request"] * million,
                  "kms": p["kms_request"] * million,
                  "dynamodb": u["request_units"]["local_read"] * p["ddb_read_unit"] * million}
        lookup.update(lambda_cost(p, u, FN_LOOKUP, "lookup"))
        call = {"api_gateway": p["apigw_request"] * million,
                "kms": p["kms_request"] * million,
                "dynamodb": u["request_units"]["put"] * write_everywhere * million}
        call.update(lambda_cost(p, u, FN_DIRECTORY, "directory"))
        for name, parts in (("per_million_lookups", lookup), ("per_million_directory_calls", call)):
            parts = {k: round(v, 3) for k, v in parts.items()}
            out[name][r] = {"parts": parts, "total": round(sum(parts.values()), 2)}

    beats = MINUTES_PER_MONTH  # one heartbeat a minute in each Region
    heartbeat = 0.0
    for r in REGIONS:
        p, u = prices["regions"][r], usage[r]
        heartbeat += beats * (p["lambda_request"] + u["memory_mb"][FN_HEARTBEAT] / 1024 * u["billed_ms"]["heartbeat"]
                              / 1000 * p["lambda_gb_second"] + u["log_bytes"]["heartbeat"] / GIB * p["logs_ingest_gb"]
                              + u["request_units"]["put"] * write_everywhere)
    fixed = {"kms_keys": round(sum(prices["regions"][r]["kms_key_month"] for r in REGIONS), 2),
             "waf_web_acl_and_rules": round(prices["waf"]["web_acl_month"] + waf_rules * prices["waf"]["rule_month"], 2),
             "heartbeat": round(heartbeat, 2)}
    fixed["total"] = round(sum(fixed.values()), 2)
    out["fixed_per_month"] = fixed
    out["storage_per_million_accounts_per_month"] = round(
        sum(usage[r]["item_bytes"] * million / GIB * prices["regions"][r]["ddb_storage_gb_month"] for r in REGIONS), 2)

    # Examples use the Region with the highest unit cost. A registration and a deregistration are two calls each.
    lookup_max = max(v["total"] for v in out["per_million_lookups"].values())
    call_max = max(v["total"] for v in out["per_million_directory_calls"].values())
    out["examples"] = []
    for lookups, registrations, deregistrations in EXAMPLES:
        calls = 2 * (registrations + deregistrations)
        variable = lookups / million * lookup_max + calls / million * call_max
        out["examples"].append({"lookups": lookups, "registrations": registrations, "deregistrations": deregistrations,
                                "lookup_cost": round(lookups / million * lookup_max, 2),
                                "directory_cost": round(calls / million * call_max, 2),
                                "fixed": fixed["total"], "total": round(variable + fixed["total"], 2)})
    out["unit_cost_used_in_examples"] = {"per_million_lookups": lookup_max, "per_million_directory_calls": call_max}
    out["import_per_million_accounts"] = round(2 * call_max, 2)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=40)
    args = ap.parse_args()
    prices = load_prices()
    usage = {}
    for r in REGIONS:
        usage[r] = measure_region(r, args.samples)
        print(r, json.dumps(usage[r]))
    response_bytes = measure_response()
    waf_rules = 3  # only-lookup-path, only-get, lookup-rate-limit (infra/edge.yaml)
    result = {"run": RUN, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "currency": "USD", "price_source": "AWS price list (pricing.us-east-1.amazonaws.com), on-demand list prices",
              "prices": prices, "usage": usage, "lookup_response_bytes": response_bytes, "waf_rules": waf_rules,
              "estimate": estimate(prices, usage, response_bytes, waf_rules)}
    path = RESULTS / "cost.json"
    path.write_text(json.dumps(result, indent=1))
    e = result["estimate"]
    for name in ("per_million_lookups", "per_million_directory_calls"):
        print(name, {r: v["total"] for r, v in e[name].items()})
    print("fixed", e["fixed_per_month"], "storage/M accounts", e["storage_per_million_accounts_per_month"])
    for x in e["examples"]:
        print(x)
    print("->", path)


if __name__ == "__main__":
    main()
