# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""What the mobile app does at login.

The app asks the directory which Region owns the email, logs in there, and
remembers the Region. When a login fails it looks the email up once more; if the
answer changed it tries the new Region once. That single retry covers a stale
remembered Region and the short window after registration in which a Region's
replica has not received the new record yet.
"""
from client import lookup


class DirectoryUnavailable(Exception):
    pass


class App:
    def __init__(self, backends, entry_region, lookup_fn=None):
        self.backends = backends
        self.entry_region = entry_region   # where latency routing sends this device
        self.remembered = {}               # email -> home Region from the last good login
        self._lookup_fn = lookup_fn

    def _lookup(self, email, trace):
        if self._lookup_fn:
            region = self._lookup_fn(self.entry_region, email)
        else:
            status, body, _ = lookup(self.entry_region, email)
            if status != 200:
                raise DirectoryUnavailable(f"{status} {body}")
            region = body["data"]["home_region"]
        trace.append(("lookup", self.entry_region, region))
        return region

    def login(self, email, first_lookup=None):
        """first_lookup lets a test supply the answer of a lookup it timed itself."""
        trace = []
        if first_lookup:
            region = first_lookup
            trace.append(("lookup", self.entry_region, region))
        else:
            region = self.remembered.get(email) or self._lookup(email, trace)
        result = self.backends[region].login(email)
        trace.append(("login", region, result["ok"]))
        retried = False
        if not result["ok"]:
            fresh = self._lookup(email, trace)
            if fresh != region:
                retried = True
                region = fresh
                result = self.backends[region].login(email)
                trace.append(("login", region, result["ok"]))
        if result["ok"]:
            self.remembered[email] = region
        else:
            self.remembered.pop(email, None)
        return {"ok": result["ok"], "region": region, "retried": retried, "trace": trace}
