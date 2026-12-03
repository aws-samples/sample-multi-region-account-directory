# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Shared helpers for the account directory Lambdas."""
import json
import os
import re
import time
import unicodedata

import boto3
from botocore.config import Config

REGION = os.environ["AWS_REGION"]
TABLE = os.environ["TABLE_NAME"]
KEY_ID = os.environ["HMAC_KEY_ID"]
# Same order in every Region: the fallback region for unknown emails depends on it.
REGIONS = os.environ["DIRECTORY_REGIONS"].split(",")
KEY_VER = 1

_cfg = Config(retries={"max_attempts": 2, "mode": "standard"}, connect_timeout=2, read_timeout=3)
ddb = boto3.client("dynamodb", config=_cfg)
kms = boto3.client("kms", config=_cfg)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class BadRequest(Exception):
    pass


def ms_since(t0):
    return round((time.perf_counter() - t0) * 1000, 1)


def normalize_email(email):
    """One rule set for every Region: NFKC, trim, lower-case. No provider-specific folding."""
    if not isinstance(email, str):
        raise BadRequest("email is required")
    e = unicodedata.normalize("NFKC", email).strip().lower()
    if len(e) > 254 or not _EMAIL_RE.match(e):
        raise BadRequest("email is not valid")
    return e


def email_key(email, timing):
    """HMAC-SHA256 of the normalized email, computed inside KMS (the key never leaves it)."""
    msg = normalize_email(email).encode("utf-8")
    t0 = time.perf_counter()
    mac = kms.generate_mac(KeyId=KEY_ID, MacAlgorithm="HMAC_SHA_256", Message=msg)["Mac"]
    timing["kms_ms"] = ms_since(t0)
    return mac.hex()


def get_item(key, consistent, timing, label):
    t0 = time.perf_counter()
    item = ddb.get_item(
        TableName=TABLE, Key={"email_key": {"S": key}}, ConsistentRead=consistent
    ).get("Item")
    timing[label] = ms_since(t0)
    return item


def parse_event(event):
    """Returns (is_direct_invoke, body dict, path parameters)."""
    if "requestContext" not in event:
        return True, event, event
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        raise BadRequest("body is not JSON")
    if not isinstance(body, dict):
        raise BadRequest("body must be an object")
    return False, body, event.get("pathParameters") or {}


def respond(status, code, message, data=None):
    return {
        "statusCode": status,
        # X-Served-Region tells a client which Region answered; it says nothing about the account.
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store",
                    "X-Served-Region": REGION},
        "body": json.dumps({"code": code, "message": message, "data": data}),
    }


def wait_until(body, direct):
    """Test hook, direct invokes only: start the DynamoDB call at an agreed wall-clock time.

    Lets a test fire requests in several Regions at the same millisecond, which a
    client on one machine cannot do. Returns the start time in epoch milliseconds.
    """
    fire_at = body.get("_fire_at_ms") if direct else None
    if fire_at:
        delay = fire_at / 1000 - time.time()
        if 0 < delay < 5:
            time.sleep(delay)
    return round(time.time() * 1000)
