# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Internal directory operations, called by the same-Region backend (IAM auth).

Every write is conditional on claim_id and on home_region being this Region, so a
Region cannot change another Region's record. Every operation is idempotent.
"""
import random
import time

from botocore.exceptions import BotoCoreError, ClientError

from common import (KEY_VER, REGION, TABLE, BadRequest, ddb, email_key, get_item,
                    ms_since, parse_event, respond, wait_until)

MAX_CONFLICT_RETRIES = 5
CCF = "ConditionalCheckFailedException"
CONFLICT = "ReplicatedWriteConflictException"


class ConflictExhausted(Exception):
    pass


def _write(call, timing):
    """Run one DynamoDB write; retry when another Region is modifying the same item."""
    for attempt in range(MAX_CONFLICT_RETRIES + 1):
        t0 = time.perf_counter()
        try:
            return call()
        except ClientError as e:
            if e.response["Error"]["Code"] != CONFLICT:
                raise
            timing["conflict_retries"] += 1
            if attempt == MAX_CONFLICT_RETRIES:
                raise ConflictExhausted()
            time.sleep(random.uniform(0.02, 0.06) * (attempt + 1))
        finally:
            timing["write_ms"].append(ms_since(t0))


def _old_item(e, key, timing):
    """The item that made a condition fail (None if there is no item)."""
    if "Item" in e.response:
        return e.response["Item"]
    return get_item(key, True, timing, "strong_read_ms")


def _mine(item, claim_id):
    return (item is not None and item["claim_id"]["S"] == claim_id
            and item["home_region"]["S"] == REGION)


def _names_values(claim_id, **status):
    values = {":c": {"S": claim_id}, ":r": {"S": REGION}}
    values.update({f":{k}": {"S": v} for k, v in status.items()})
    return {"#s": "status"}, values


def op_claim(key, claim_id, timing):
    now = str(int(time.time()))
    item = {
        "email_key": {"S": key}, "home_region": {"S": REGION}, "status": {"S": "PENDING"},
        "claim_id": {"S": claim_id}, "key_ver": {"N": str(KEY_VER)},
        "created_at": {"N": now}, "updated_at": {"N": now},
    }
    try:
        _write(lambda: ddb.put_item(
            TableName=TABLE, Item=item,
            ConditionExpression="attribute_not_exists(email_key)",
            ReturnValuesOnConditionCheckFailure="ALL_OLD"), timing)
        return 200, 0, "ok", {"claimed": True, "repeat": False}
    except ClientError as e:
        if e.response["Error"]["Code"] != CCF:
            raise
        if _mine(_old_item(e, key, timing), claim_id):
            return 200, 0, "ok", {"claimed": True, "repeat": True}
        return 409, 4091, "EMAIL_TAKEN", None


def _transition(key, claim_id, timing, target, allowed):
    names, values = _names_values(claim_id, t=target, **{f"a{i}": s for i, s in enumerate(allowed)})
    values[":now"] = {"N": str(int(time.time()))}
    allowed_refs = ", ".join(f":a{i}" for i in range(len(allowed)))
    try:
        _write(lambda: ddb.update_item(
            TableName=TABLE, Key={"email_key": {"S": key}},
            UpdateExpression="SET #s = :t, updated_at = :now",
            ConditionExpression=f"claim_id = :c AND home_region = :r AND #s IN ({allowed_refs})",
            ExpressionAttributeNames=names, ExpressionAttributeValues=values,
            ReturnValuesOnConditionCheckFailure="ALL_OLD"), timing)
        return 200, 0, "ok", {"status": target}
    except ClientError as e:
        if e.response["Error"]["Code"] != CCF:
            raise
        return 409, 4092, "RECORD_MISMATCH", None


def _remove(key, claim_id, timing, required):
    names, values = _names_values(claim_id, q=required)
    try:
        _write(lambda: ddb.delete_item(
            TableName=TABLE, Key={"email_key": {"S": key}},
            ConditionExpression="claim_id = :c AND home_region = :r AND #s = :q",
            ExpressionAttributeNames=names, ExpressionAttributeValues=values,
            ReturnValuesOnConditionCheckFailure="ALL_OLD"), timing)
        return 200, 0, "ok", {"removed": True, "repeat": False}
    except ClientError as e:
        if e.response["Error"]["Code"] != CCF:
            raise
        if _old_item(e, key, timing) is None:  # already gone: same result as a repeat call
            return 200, 0, "ok", {"removed": True, "repeat": True}
        return 409, 4092, "RECORD_MISMATCH", None


def op_resolve(key, claim_id, timing):
    item = get_item(key, True, timing, "strong_read_ms")
    if item is None:
        return 200, 0, "ok", {"found": False}
    return 200, 0, "ok", {
        "found": True, "home_region": item["home_region"]["S"], "status": item["status"]["S"],
        "is_local": item["home_region"]["S"] == REGION,
        "claim_match": bool(claim_id) and item["claim_id"]["S"] == claim_id,
    }


OPS = {
    "claim": op_claim,
    "activate": lambda k, c, t: _transition(k, c, t, "ACTIVE", ["PENDING", "ACTIVE"]),
    "abort": lambda k, c, t: _remove(k, c, t, "PENDING"),
    "begin-delete": lambda k, c, t: _transition(k, c, t, "DELETING", ["ACTIVE", "PENDING", "DELETING"]),
    "release": lambda k, c, t: _remove(k, c, t, "DELETING"),
    "resolve": op_resolve,
}


def handler(event, context):
    t_all = time.perf_counter()
    timing = {"write_ms": [], "conflict_retries": 0}
    try:
        direct, body, params = parse_event(event)
        op = params.get("op")
        if op not in OPS:
            raise BadRequest("unknown operation")
        claim_id = body.get("claim_id") or ""
        if op != "resolve" and not (isinstance(claim_id, str) and 8 <= len(claim_id) <= 64):
            raise BadRequest("claim_id is required")
        key = email_key(body.get("email"), timing)
        timing["started_at_ms"] = wait_until(body, direct)
        status, code, message, data = OPS[op](key, claim_id, timing)
        timing["done_at_ms"] = round(time.time() * 1000)
    except BadRequest as e:
        return respond(400, 4000, str(e))
    except ConflictExhausted:
        status, code, message, data = 503, 5031, "WRITE_CONFLICT_RETRY_LATER", None
    except (ClientError, BotoCoreError) as e:
        # The caller keeps its task journal entry and retries; nothing is assumed about the write.
        print("directory call failed:", type(e).__name__, e)
        status, code, message = 503, 5030, "DIRECTORY_UNAVAILABLE"
        data = {"error": e.response["Error"]["Code"] if isinstance(e, ClientError) else type(e).__name__}

    timing["total_ms"] = ms_since(t_all)
    data = dict(data or {})
    data["debug"] = {"served_from": REGION, "timing": timing}
    return respond(status, code, message, data)
