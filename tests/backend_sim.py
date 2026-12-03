# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Stand-in for one Region's business backend.

It keeps what the real backend would keep in its regional database: the account
table, some business rows, and the task journal that drives reconciliation.
Only the storage is simulated (SQLite); every directory call goes to the real
deployed service in that Region.
"""
import sqlite3
import threading
import uuid

from client import internal


class Crash(Exception):
    """The backend process died at this point."""


class RegionBackend:
    def __init__(self, region):
        self.region = region
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.lock = threading.Lock()
        self.db.executescript("""
            CREATE TABLE account (email TEXT PRIMARY KEY, claim_id TEXT, state TEXT);
            CREATE TABLE business (email TEXT, kind TEXT);
            CREATE TABLE task (id INTEGER PRIMARY KEY, type TEXT, email TEXT, claim_id TEXT, state TEXT);
        """)

    # -- storage helpers -------------------------------------------------
    def _x(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def account(self, email):
        return self._x("SELECT email, claim_id, state FROM account WHERE email=?", (email,)).fetchone()

    def _task(self, type_, email, claim_id):
        return self._x("INSERT INTO task (type, email, claim_id, state) VALUES (?,?,?, 'STARTED')",
                       (type_, email, claim_id)).lastrowid

    def _done(self, task_id, state="DONE"):
        self._x("UPDATE task SET state=? WHERE id=?", (state, task_id))

    def open_tasks(self):
        return self._x("SELECT id, type, email, claim_id FROM task WHERE state='STARTED'").fetchall()

    def _create_account(self, email, claim_id):
        self._x("INSERT INTO account VALUES (?,?, 'ACTIVE')", (email, claim_id))
        for kind in ("profile", "item", "file"):
            self._x("INSERT INTO business VALUES (?,?)", (email, kind))

    def _delete_data(self, email):
        self._x("DELETE FROM business WHERE email=?", (email,))
        self._x("DELETE FROM account WHERE email=?", (email,))

    def _call(self, op, email, claim_id=None):
        _, body, _ = internal(self.region, op, email, claim_id)
        return body

    # -- flows -----------------------------------------------------------
    def register(self, email, crash=None):
        claim_id = uuid.uuid4().hex
        task = self._task("REGISTER", email, claim_id)
        body = self._call("claim", email, claim_id)
        if body["code"] == 4091:
            self._done(task, "REJECTED")
            return {"ok": False, "reason": "EMAIL_TAKEN"}
        if body["code"] != 0:
            return {"ok": False, "reason": body["message"]}
        if crash == "after_claim":
            raise Crash()
        self._create_account(email, claim_id)
        if crash == "after_account":
            raise Crash()
        if self._call("activate", email, claim_id)["code"] == 0:
            self._done(task)
        return {"ok": True, "claim_id": claim_id}

    def login(self, email):
        """One answer for every failure: unknown email, an account that lives in another
        Region, an account being deleted. Anything more specific would tell an anonymous
        caller whether the email is registered. The app finds the right Region by looking
        the email up again (see app_sim.py)."""
        row = self.account(email)
        if row and row[2] == "ACTIVE":
            return {"ok": True}
        return {"ok": False, "reason": "INVALID_CREDENTIALS"}

    def delete_account(self, email, data_delete_fails=False):
        row = self.account(email)
        if not row:
            return {"ok": False, "reason": "NO_ACCOUNT"}
        claim_id = row[1]
        self._x("UPDATE account SET state='DELETING' WHERE email=?", (email,))
        task = self._task("DELETE", email, claim_id)
        body = self._call("begin-delete", email, claim_id)
        if body["code"] != 0:
            return {"ok": False, "reason": body["message"]}
        return self._finish_delete(task, email, claim_id, data_delete_fails)

    def _finish_delete(self, task, email, claim_id, data_delete_fails):
        if data_delete_fails:
            return {"ok": False, "reason": "DATA_DELETE_FAILED"}
        self._delete_data(email)
        if self._call("release", email, claim_id)["code"] == 0:
            self._done(task)
            return {"ok": True}
        return {"ok": False, "reason": "RELEASE_FAILED"}

    def change_email(self, old, new):
        row = self.account(old)
        new_claim = uuid.uuid4().hex
        body = self._call("claim", new, new_claim)
        if body["code"] != 0:
            return {"ok": False, "reason": body["message"]}
        self._x("UPDATE account SET email=?, claim_id=? WHERE email=?", (new, new_claim, old))
        self._x("UPDATE business SET email=? WHERE email=?", (new, old))
        self._call("activate", new, new_claim)
        self._call("begin-delete", old, row[1])
        self._call("release", old, row[1])
        return {"ok": True}

    def reconcile(self, data_delete_fails=False):
        """The periodic job: finish every task the journal still shows as started."""
        actions = []
        for task, type_, email, claim_id in self.open_tasks():
            row = self.account(email)
            if type_ == "REGISTER":
                if row and row[1] == claim_id:
                    code = self._call("activate", email, claim_id)["code"]
                    actions.append(("activate", email, code))
                else:
                    code = self._call("abort", email, claim_id)["code"]
                    actions.append(("abort", email, code))
                if code == 0:
                    self._done(task)
            elif type_ == "DELETE":
                # begin-delete may not have gone through when the task was interrupted; it is
                # idempotent, so repeat it. Data is deleted only once the record is DELETING.
                code = self._call("begin-delete", email, claim_id)["code"]
                if code == 4092:
                    # No record of this claim any more: the release went through before the
                    # task was marked done (or the email was registered again since).
                    state = self._call("resolve", email, claim_id)
                    if state["code"] == 0 and not (state["data"].get("found") and state["data"].get("claim_match")):
                        self._done(task)
                        actions.append(("already_released", email, {"ok": True}))
                    continue
                if code != 0:
                    actions.append(("begin-delete", email, {"ok": False, "reason": "DIRECTORY_CALL_FAILED"}))
                    continue
                r = self._finish_delete(task, email, claim_id, data_delete_fails)
                actions.append(("finish_delete", email, r))
        return actions
