# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Thin clients for the deployed directory service, used by the test scripts."""
import json
import os
import pathlib
import threading
import time
import urllib.parse

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config

ROOT = pathlib.Path(__file__).resolve().parent.parent
# Where test scripts write their results; set GAD_RESULTS to keep runs apart.
RESULTS = ROOT / "results" / os.environ.get("GAD_RESULTS", "local")
RESULTS.mkdir(parents=True, exist_ok=True)
OUT = json.loads((ROOT / "outputs.json").read_text())
REGIONS = list(OUT["regions"])
# Names follow the prefix the service was deployed with (deploy.sh --prefix, default gad).
PREFIX = OUT.get("prefix", "gad")
FN_LOOKUP, FN_DIRECTORY, FN_HEARTBEAT = f"{PREFIX}-lookup", f"{PREFIX}-directory", f"{PREFIX}-heartbeat"
PROJECT_TAG = f"{PREFIX}-poc"

_session = boto3.Session()
_local = threading.local()
_lambda = {r: _session.client("lambda", region_name=r,
                              config=Config(retries={"max_attempts": 2}, read_timeout=30))
           for r in REGIONS}


def _http(region):
    # One keep-alive connection per thread and Region, so timings exclude TLS handshakes.
    if not hasattr(_local, "s"):
        _local.s = {}
    if region not in _local.s:
        _local.s[region] = requests.Session()
    return _local.s[region]


def _parse(r):
    try:
        return r.json()
    except ValueError:
        return {"raw": r.text[:200]}


def lookup(region, email, **options):
    """Lookup in one chosen Region, by invoking that Region's function directly (IAM).

    The public entry picks the Region itself, so tests that need a particular Region
    go this way. Returns (status, body, client_ms), like an HTTP call would.
    """
    t0 = time.perf_counter()
    r = _lambda[region].invoke(FunctionName=FN_LOOKUP, Payload=json.dumps({"email": email, **options}).encode())
    out = json.loads(r["Payload"].read())
    if "statusCode" not in out:
        raise RuntimeError(f"{FN_LOOKUP} in {region} failed: {out}")
    return out["statusCode"], json.loads(out["body"]), round((time.perf_counter() - t0) * 1000, 1)


def lookup_global(email, method="GET", path="/api/v1/account/lookup"):
    """Lookup through the public entry (CloudFront). Returns (status, body, client_ms, served_region)."""
    headers = {"x-lookup-email": urllib.parse.quote(email)} if email is not None else {}
    t0 = time.perf_counter()
    r = _http("global").request(method, OUT["lookup_url"] + path, headers=headers, timeout=20)
    return (r.status_code, _parse(r), round((time.perf_counter() - t0) * 1000, 1),
            r.headers.get("X-Served-Region"))


def internal(region, op, email, claim_id=None, signed=True):
    """Internal call with SigV4 (IAM) auth. Returns (http_status, body, client_ms)."""
    url = OUT["regions"][region]["api"] + f"/internal/v1/directory/{op}"
    payload = {"email": email}
    if claim_id:
        payload["claim_id"] = claim_id
    body = json.dumps(payload)
    headers = {"Content-Type": "application/json"}
    if signed:
        req = AWSRequest(method="POST", url=url, data=body, headers=headers)
        SigV4Auth(_session.get_credentials().get_frozen_credentials(), "execute-api", region).add_auth(req)
        headers = dict(req.headers)
    t0 = time.perf_counter()
    r = _http(region).post(url, data=body, headers=headers, timeout=30)
    return r.status_code, _parse(r), round((time.perf_counter() - t0) * 1000, 1)


def invoke(region, fn, payload):
    """Direct Lambda invoke (IAM). Returns the function's response body, with debug timings."""
    r = _lambda[region].invoke(FunctionName=fn, Payload=json.dumps(payload).encode())
    out = json.loads(r["Payload"].read())
    if "body" not in out:
        raise RuntimeError(f"{fn} in {region} failed: {out}")
    return json.loads(out["body"])
