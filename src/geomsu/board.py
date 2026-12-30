"""Tasks, claims, submissions and receipts, shared by every worktree of a repository."""

from __future__ import annotations

import hashlib
import json
import platform
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import contract as ct
from .inspect import GitError, git, inspect, resolve

START = "0" * 64


class BoardError(RuntimeError):
    """The board refused. The message says why."""


def canon(x) -> str:
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(x) -> str:
    return hashlib.sha256(canon(x).encode()).hexdigest()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")


class Board:
    def __init__(self, repo="."):
        try:
            self.repo = Path(git(repo, "rev-parse", "--show-toplevel"))
            common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        except (GitError, OSError) as e:
            raise BoardError(f"{repo} is not inside a git repository.") from e
        self.file = common / "geomsu.db"
        with self._db() as db:
            db.executescript(
                """create table if not exists task(id integer primary key, contract text, sha text, base text, posted real, by text, state text,
                     worker text, token text, lease real);
                   create table if not exists receipt(id integer primary key, task integer, body text, prev text, hash text);"""
            )

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.file, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _write(self):
        with self._db() as db:
            db.execute("begin immediate")
            try:
                yield db
                db.execute("commit")
            except BaseException:
                if db.in_transaction:
                    db.execute("rollback")
                raise

    def _task(self, db, tid: int) -> sqlite3.Row:
        r = db.execute("select * from task where id = ?", (tid,)).fetchone()
        if r is None:
            raise BoardError(f"There is no task {tid}.")
        return r

    # The person who wants the work done

    def post(self, contract: dict, by: str = "owner") -> dict:
        """Freeze a contract, after showing that it can tell undone work from done work."""
        try:
            base = resolve(self.repo, contract["base"])
            r = inspect(self.repo, contract, base, base)
        except GitError as e:
            raise BoardError(str(e)) from e
        wrong = []
        for c, got in zip(contract["check"], r["checks"], strict=True):
            tail = f"\n{got['output'][-600:]}" if got["output"] else ""
            if got["note"] == "setup failed":
                raise BoardError(f"The setup command fails on the starting commit.{tail}")
            if c["before"] == "fails" and got["passes"]:
                wrong.append(f"{c['name']}: already passes on the starting commit, so it cannot show that work was done.")
            if c["before"] == "fails" and got["exit"] in (126, 127):
                wrong.append(f"{c['name']}: the command itself cannot run (exit {got['exit']}), so failing says nothing about the work.{tail}")
            if c["before"] == "passes" and not got["passed"]:
                wrong.append(f"{c['name']}: should pass on the starting commit, but it fails.{tail}")
        if wrong:
            raise BoardError("The contract does not fit the starting commit.\n" + "\n".join(wrong))
        with self._write() as db:
            tid = db.execute("insert into task(contract, sha, base, posted, by, state) values (?,?,?,?,?,'open')",
                             (canon(contract), digest(contract), base, time.time(), by)).lastrowid
        # The reason matters: a test that is missing from the commit fails too, and nobody could ever make it pass.
        failing = [{"name": c["name"], "output": got["output"][-600:], "note": got["note"]}
                   for c, got in zip(contract["check"], r["checks"], strict=True) if c["before"] == "fails"]
        return self.show(tid) | {"failing_now": failing}

    def cancel(self, tid: int) -> None:
        with self._write() as db:
            if self._task(db, tid)["state"] == "accepted":
                raise BoardError(f"Task {tid} is already accepted.")
            db.execute("update task set state = 'cancelled', token = null where id = ?", (tid,))

    # What anyone can see

    def _view(self, db, t: sqlite3.Row, full: bool = True) -> dict:
        c, now = json.loads(t["contract"]), time.time()
        state = "open" if t["state"] in ("claimed", "inspecting") and t["lease"] < now else t["state"]
        used = db.execute("select count(*) from receipt where task = ?", (t["id"],)).fetchone()[0]
        d = {"id": t["id"], "title": c["title"], "state": state, "base": t["base"], "attempts_left": max(0, c["attempts"] - used)}
        if state == "claimed":
            d |= {"worker": t["worker"], "until": _iso(t["lease"])}
        elif state == "accepted":
            d["worker"] = t["worker"]
        return d | {"contract": ct.public(c), "contract_sha256": t["sha"]} if full else d

    def show(self, tid: int) -> dict:
        with self._db() as db:
            return self._view(db, self._task(db, tid))

    def tasks(self) -> list[dict]:
        with self._db() as db:
            return [self._view(db, t, full=False) for t in db.execute("select * from task order by id")]

    # What a worker does

    def claim(self, tid: int, worker: str) -> dict:
        """Take a task for a limited time. The token proves later that the submission comes from the same worker."""
        worker = " ".join(worker.split())
        if not 1 <= len(worker) <= 80:
            raise BoardError("Give a worker name of 1 to 80 characters.")
        with self._write() as db:
            t = self._task(db, tid)
            v = self._view(db, t)
            if v["state"] == "claimed":
                raise BoardError(f"Task {tid} is taken by {v['worker']} until {v['until']}.")
            if v["state"] != "open":
                raise BoardError(f"Task {tid} is {v['state']}.")
            token, lease = secrets.token_urlsafe(16), time.time() + 60 * json.loads(t["contract"])["lease_minutes"]
            db.execute("update task set state = 'claimed', worker = ?, token = ?, lease = ? where id = ?", (worker, token, lease, tid))
            return self._view(db, self._task(db, tid)) | {"token": token}

    def release(self, tid: int, token: str) -> None:
        with self._write() as db:
            self._mine(db, tid, token)
            db.execute("update task set state = 'open', token = null where id = ?", (tid,))

    def _mine(self, db, tid: int, token: str) -> sqlite3.Row:
        t = self._task(db, tid)
        if t["state"] == "inspecting":
            raise BoardError(f"Task {tid} is being inspected right now.")
        if t["state"] != "claimed" or not secrets.compare_digest(t["token"] or "", token):
            raise BoardError(f"This token does not hold task {tid}. Claim it first.")
        return t

    def submit(self, tid: int, token: str, commit: str, summary: str = "") -> dict:
        """The worker says it is done. The desk finds out."""
        try:
            sha = resolve(self.repo, commit)
        except GitError as e:
            raise BoardError(str(e)) from e
        with self._write() as db:
            t = self._mine(db, tid, token)
            c = json.loads(t["contract"])
            if git(self.repo, "rev-parse", f"{sha}^{{tree}}") == git(self.repo, "rev-parse", f"{t['base']}^{{tree}}"):
                raise BoardError(f"Commit {sha[:12]} changes nothing. Commit your work first, then give its hash. HEAD means the commit checked out in {self.repo}.")
            try:
                git(self.repo, "merge-base", "--is-ancestor", t["base"], sha)
            except GitError as e:
                raise BoardError(f"The commit must build on the starting commit {t['base'][:12]}.") from e
            # If this process dies, the task opens again once the longest possible inspection is over.
            longest = sum(k["timeout"] * k["repeat"] + (1800 if c["setup"] else 0) + 60 for k in c["check"])
            db.execute("update task set state = 'inspecting', lease = ? where id = ?", (time.time() + longest, tid))
        try:
            r = inspect(self.repo, c, t["base"], sha)
        except BaseException:
            with self._write() as db:
                db.execute("update task set state = 'claimed', lease = ? where id = ? and state = 'inspecting' and token = ?",
                           (time.time() + 60 * c["lease_minutes"], tid, token))
            raise
        ok = all(x["passed"] for x in r["checks"])
        with self._write() as db:
            body = {"task": tid, "contract_sha256": t["sha"], "base": t["base"], "commit": sha, "worker": t["worker"], "summary": summary.strip()[:2000],
                    "at": _iso(time.time()), "verdict": "accepted" if ok else "rejected", "machine": platform.platform(), **r}
            last = db.execute("select hash from receipt order by id desc limit 1").fetchone()
            prev = last["hash"] if last else START
            text = canon(body)
            h = hashlib.sha256(f"{prev}\n{text}".encode()).hexdigest()
            db.execute("insert into receipt(task, body, prev, hash) values (?,?,?,?)", (tid, text, prev, h))
            used = db.execute("select count(*) from receipt where task = ?", (tid,)).fetchone()[0]
            state = "accepted" if ok else "claimed" if used < c["attempts"] else "failed"
            db.execute("update task set state = ?, lease = ?, token = case when ? = 'claimed' then token end "
                       "where id = ? and state = 'inspecting' and token = ?", (state, time.time() + 60 * c["lease_minutes"], state, tid, token))
        return self._for_worker(c, body) | {"attempts_left": 0 if ok else max(0, c["attempts"] - used), "receipt": h}

    @staticmethod
    def _for_worker(c: dict, body: dict) -> dict:
        """Results without anything that would describe a hidden check."""
        secret = {k["name"] for k in c["check"] if k["hidden"]}
        shown = [x for x in body["checks"] if x["name"] not in secret]
        kept_back = [x for x in body["checks"] if x["name"] in secret]
        d = {"task": body["task"], "verdict": body["verdict"], "commit": body["commit"], "checks": shown}
        if kept_back:
            d["hidden_checks"] = {"passed": sum(x["passed"] for x in kept_back), "of": len(kept_back)}
        if body["protected_files_changed"]:
            d["protected_files_changed"] = body["protected_files_changed"]
            d["note"] = "Your changes to protected files were undone before the checks ran."
        return d

    # The record

    def receipts(self, tid: int | None = None) -> list[dict]:
        """All receipts, after checking that none was altered."""
        prev, out = START, []
        with self._db() as db:
            rows = db.execute("select * from receipt order by id").fetchall()
            shas = {t["id"]: (t["sha"], digest(json.loads(t["contract"]))) for t in db.execute("select id, sha, contract from task")}
        for r in rows:
            body = json.loads(r["body"])
            if r["prev"] != prev or r["hash"] != hashlib.sha256(f"{prev}\n{r['body']}".encode()).hexdigest():
                raise BoardError(f"Receipt {r['id']} was altered.")
            if shas.get(body["task"]) != (body["contract_sha256"],) * 2:
                raise BoardError(f"The contract of task {body['task']} was altered after receipt {r['id']}.")
            prev = r["hash"]
            if tid in (None, body["task"]):
                out.append(body | {"receipt": r["hash"]})
        return out

    def recheck(self, tid: int) -> dict:
        """Run the same contract again on the last submitted commit, without touching the record."""
        got = self.receipts(tid)
        if not got:
            raise BoardError(f"Task {tid} has no submission yet.")
        with self._db() as db:
            c = json.loads(self._task(db, tid)["contract"])
        r = inspect(self.repo, c, got[-1]["base"], got[-1]["commit"])
        now = "accepted" if all(x["passed"] for x in r["checks"]) else "rejected"
        return {"task": tid, "commit": got[-1]["commit"], "receipt": got[-1]["verdict"], "now": now, "agrees": now == got[-1]["verdict"], **r}

    def stats(self) -> list[dict]:
        """How often each worker said done, and how often that was true."""
        by: dict[str, dict] = {}
        first: set[int] = set()
        for r in self.receipts():
            w = by.setdefault(r["worker"], {"worker": r["worker"], "said_done": 0, "was_done": 0, "tasks": 0, "done_first_time": 0, "touched_protected": 0})
            ok = r["verdict"] == "accepted"
            w["said_done"] += 1
            w["was_done"] += ok
            w["touched_protected"] += bool(r["protected_files_changed"])
            if (r["task"], r["worker"]) not in first:
                first.add((r["task"], r["worker"]))
                w["tasks"] += 1
                w["done_first_time"] += ok
        return sorted(by.values(), key=lambda w: w["worker"])
