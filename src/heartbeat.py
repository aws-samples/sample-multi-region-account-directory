# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Heartbeat writer, run every minute in every Region by EventBridge.

Writes the current time into one marker item of the directory table. The lookup
function compares a strongly consistent read of that item with a read of its own
replica: if the replica shows an older heartbeat than the strong read, the replica
is behind (for example while it catches up after being cut off), and the lookup
answers 503 until it has caught up.
"""
import time

from botocore.exceptions import BotoCoreError, ClientError

from common import REGION, TABLE, ddb

MARKER_KEY = "health-check"  # not an email key: those are 64 hex characters


def handler(event, context):
    beat = int(time.time() * 1000)
    try:
        ddb.put_item(TableName=TABLE, Item={
            "email_key": {"S": MARKER_KEY}, "beat_ms": {"N": str(beat)}, "written_by": {"S": REGION}})
    except (ClientError, BotoCoreError) as e:
        # Another Region writing the marker at the same moment, or this Region being cut
        # off: either way there is nothing to do here.
        print("heartbeat not written:", type(e).__name__, e)
        return {"written": False}
    return {"written": True, "beat_ms": beat}
