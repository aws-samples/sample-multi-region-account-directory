#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""From several AWS Regions, see which directory Region the public entry picks and how long a lookup takes.

Usage: geo_test.py [--samples N]

Creates a throwaway Lambda function in each vantage Region, has it call the public
entry, and deletes it again. The functions run with a throwaway role that may only
write logs; it is deleted at the end as well. The callers are in AWS data centres, so the figures
show routing and network distance, not what a phone on a mobile network gets.
Writes geo.json into the results directory.
"""
import argparse
import io
import json
import time
import uuid
import zipfile

import boto3

from client import OUT, PREFIX, PROJECT_TAG, RESULTS

RUN = uuid.uuid4().hex[:8]
VANTAGE = ["us-west-2", "us-east-1", "sa-east-1", "eu-west-1", "eu-central-1", "ap-south-1",
           "ap-southeast-1", "ap-northeast-1", "ap-southeast-2"]

PROBE = '''
import http.client, json, time, urllib.parse

def handler(event, context):
    host, n = event["host"], event["samples"]
    conn = http.client.HTTPSConnection(host, timeout=20)
    out = []
    for i in range(n + 3):
        email = urllib.parse.quote("geo-%s-%d@example.com" % (event["run"], i))
        t0 = time.perf_counter()
        conn.request("GET", "/api/v1/account/lookup", headers={"x-lookup-email": email})
        r = conn.getresponse()
        r.read()
        ms = round((time.perf_counter() - t0) * 1000, 1)
        if i >= 3:  # the first requests include connection setup
            out.append([r.status, r.getheader("X-Served-Region"), r.getheader("X-Amz-Cf-Pop"), ms])
    return out
'''


BASIC_EXECUTION = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"


def create_probe_role(iam, name):
    """A role for the throwaway functions: Lambda may assume it, and it may only write logs."""
    arn = iam.create_role(
        RoleName=name, Description="Throwaway role of geo_test.py; safe to delete",
        AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole"}]}),
        Tags=[{"Key": "Project", "Value": PROJECT_TAG}])["Role"]["Arn"]
    iam.attach_role_policy(RoleName=name, PolicyArn=BASIC_EXECUTION)
    return arn


def delete_probe_role(iam, name):
    try:
        iam.detach_role_policy(RoleName=name, PolicyArn=BASIC_EXECUTION)
        iam.delete_role(RoleName=name)
    except Exception as e:
        print("probe role not removed:", name, str(e)[:120])


def create_function(lam, **kwargs):
    """Lambda may not see a new role for some seconds; retry while it says so."""
    for attempt in range(12):
        try:
            return lam.create_function(**kwargs)
        except lam.exceptions.InvalidParameterValueException as e:
            if "cannot be assumed" not in str(e) or attempt == 11:
                raise
            time.sleep(5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=30)
    args = ap.parse_args()
    iam = boto3.client("iam")
    role_name = f"{PREFIX}-geo-probe-{RUN}"
    role_arn = create_probe_role(iam, role_name)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("probe.py", PROBE)
    host = OUT["lookup_url"].replace("https://", "")
    result = {"run": RUN, "samples": args.samples, "vantage": {}}
    for region in VANTAGE:
        lam = boto3.client("lambda", region_name=region)
        name = f"{PREFIX}-geo-probe-{RUN}"
        try:
            create_function(lam, FunctionName=name, Runtime="python3.13", Handler="probe.handler",
                            Role=role_arn, Timeout=60, MemorySize=256,
                            Code={"ZipFile": buf.getvalue()}, Tags={"Project": PROJECT_TAG})
            lam.get_waiter("function_active_v2").wait(FunctionName=name)
            r = lam.invoke(FunctionName=name, Payload=json.dumps(
                {"host": host, "samples": args.samples, "run": RUN}).encode())
            rows = json.loads(r["Payload"].read())
            ms = sorted(x[3] for x in rows)
            result["vantage"][region] = {
                "status": sorted({x[0] for x in rows}), "served_by": sorted({str(x[1]) for x in rows}),
                "edge": sorted({str(x[2]) for x in rows}),
                "p50_ms": ms[len(ms) // 2], "p90_ms": ms[int(len(ms) * 0.9)], "max_ms": ms[-1]}
        except Exception as e:
            result["vantage"][region] = {"error": str(e)[:200]}
        finally:
            try:
                lam.delete_function(FunctionName=name)
            except Exception:
                pass
        print(region, result["vantage"][region])
    delete_probe_role(iam, role_name)
    (RESULTS / "geo.json").write_text(json.dumps(result, indent=1))

    # Lambda creates a log group for each throwaway function, some seconds after the
    # invocation. Remove them; a group that shows up later than this stays behind, empty.
    pending = set(VANTAGE)
    for _ in range(4):
        time.sleep(8)
        for region in sorted(pending):
            logs = boto3.client("logs", region_name=region)
            try:
                logs.delete_log_group(logGroupName=f"/aws/lambda/{PREFIX}-geo-probe-{RUN}")
                pending.discard(region)
            except logs.exceptions.ResourceNotFoundException:
                pass
            except Exception as e:
                print("log group not removed in", region, str(e)[:120])
                pending.discard(region)


if __name__ == "__main__":
    main()
