# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Public lookup: email -> home_region. Read-only, reached through CloudFront.

    GET /api/v1/account/lookup
    x-lookup-email: <email, percent-encoded>

Reads only this Region's replica. A registered and an unregistered email both
cost one local read, so the response time does not tell them apart. The price is
a short window after a registration elsewhere in which this Region does not see
the new record yet and answers with the fallback region; the app covers that by
looking the email up once more when a login fails.

A replica that is cut off from the other Regions still answers local reads, with
data that gets older by the minute, and it stays behind for a while after it is
reconnected. So the function checks now and then that a strongly consistent read
works and that its own replica already shows the latest heartbeat, and answers 503
while either is not the case. CloudFront then sends the request to the next Region.
"""
import time
import urllib.parse

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from common import (REGION, REGIONS, TABLE, BadRequest, email_key, get_item, ms_since, respond,
                    wait_until)

LOOKUP_PATH = "/api/v1/account/lookup"
EMAIL_HEADER = "x-lookup-email"

PROBE_INTERVAL = 30   # seconds between health probes while healthy
RETRY_INTERVAL = 5    # seconds between probes while unhealthy
HOLD_DOWN = 30        # seconds to keep answering 503 after the replica looks healthy again
MARKER_KEY = "health-check"  # written every minute by heartbeat.py in every Region

# One attempt and short timeouts: when the replica is cut off, fail fast so that
# CloudFront can move on to the next Region.
_probe_client = boto3.client("dynamodb", config=Config(
    retries={"total_max_attempts": 1}, connect_timeout=1, read_timeout=2))
_health = {"ok": None, "checked": 0.0, "hold_until": 0.0}


def _beat(consistent):
    item = _probe_client.get_item(TableName=TABLE, Key={"email_key": {"S": MARKER_KEY}},
                                  ConsistentRead=consistent).get("Item")
    return int(item["beat_ms"]["N"]) if item and "beat_ms" in item else 0


def _replica_is_current():
    """A strong read must work, and this replica must already show the heartbeat it returns."""
    latest = _beat(True)
    if _beat(False) >= latest:
        return True
    # Deliberate wait, not a leftover: the heartbeat may have been written a moment ago, so give
    # replication a moment before the second local read decides whether this replica is behind.
    time.sleep(0.3)  # nosemgrep
    return _beat(False) >= latest


def directory_healthy(timing, force=False):
    """True while this replica is connected and current. Probes at most once per interval per instance.

    A replica that has just been reconnected passes the probe a few seconds before it has
    received the newest records, so after a failed probe the instance waits HOLD_DOWN
    seconds beyond the first good one before it answers again.
    """
    interval = PROBE_INTERVAL if _health["ok"] else RETRY_INTERVAL
    if force or _health["ok"] is None or time.monotonic() - _health["checked"] >= interval:
        was_unhealthy = _health["ok"] is False
        t0 = time.perf_counter()
        try:
            _health["ok"] = _replica_is_current()
            if not _health["ok"]:
                print("health probe: replica is behind the latest heartbeat")
        except (ClientError, BotoCoreError) as e:
            print("health probe failed:", type(e).__name__, e)
            _health["ok"] = False
        _health["checked"] = time.monotonic()
        if _health["ok"] and was_unhealthy:
            _health["hold_until"] = _health["checked"] + HOLD_DOWN
        timing["probe_ms"] = ms_since(t0)
    return _health["ok"] and time.monotonic() >= _health["hold_until"]


def parse(event):
    """Returns (is_direct_invoke, email, options). Raises BadRequest."""
    if "requestContext" not in event:  # direct invoke with lambda:InvokeFunction (tests, measurements)
        return True, event.get("email"), event
    http = event["requestContext"].get("http", {})
    if event.get("rawPath") != LOOKUP_PATH or http.get("method") != "GET":
        raise BadRequest("not found")
    value = (event.get("headers") or {}).get(EMAIL_HEADER)
    return False, urllib.parse.unquote(value) if value else None, {}


def handler(event, context):
    t_all = time.perf_counter()
    timing = {}
    try:
        direct, email, options = parse(event)
        if not directory_healthy(timing, force=bool(options.get("_probe_now"))):
            return respond(503, 5030, "DIRECTORY_UNAVAILABLE")
        key = email_key(email, timing)
    except BadRequest as e:
        return respond(404 if str(e) == "not found" else 400, 4000, str(e))
    except (ClientError, BotoCoreError) as e:
        print("key derivation failed:", type(e).__name__, e)
        return respond(503, 5030, "DIRECTORY_UNAVAILABLE")

    started_at = wait_until(options, direct)
    try:
        item = get_item(key, False, timing, "read_ms")
    except (ClientError, BotoCoreError) as e:
        # Do not guess a region when the directory cannot be read: tell the client to retry.
        print("directory read failed:", type(e).__name__, e)
        return respond(503, 5030, "DIRECTORY_UNAVAILABLE")

    if item:
        home = item["home_region"]["S"]
    else:
        # Not on this replica: answer with a region derived from the key, so the same
        # email always gets the same answer and the reply looks like any other.
        home = REGIONS[int(key[:8], 16) % len(REGIONS)]

    data = {"home_region": home}
    if direct:  # only reachable with lambda:InvokeFunction, used for measurements
        timing["total_ms"] = ms_since(t_all)
        data["debug"] = {"path": "hit" if item else "miss", "served_from": REGION,
                         "timing": timing, "started_at_ms": started_at}
    return respond(200, 0, "ok", data)
