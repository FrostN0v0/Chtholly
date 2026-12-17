"""SQLite-owned isolated jobs, bounded topic snapshots, and completion receipt history."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex
from time import time
from typing import Any

from .protocol import WorkspaceError, encode, validate_files

_ACTIVE = ("queued", "starting", "running")
_TERMINAL = ("succeeded", "failed", "cancelled", "timed_out", "interrupted")
_MAX_TOPICS = 256
_MAX_JOBS = 1024


@dataclass(frozen=True, slots=True)
class WorkspaceKey:
    platform: str
    account: str
    channel: str
    scope: int
    topic: int
    member: str

    def packed(self) -> str:
        identity = (self.platform, self.account, self.channel, self.scope, self.topic, self.member)
        return json.dumps(identity, ensure_ascii=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class Job:
    ref: str
    owner: WorkspaceKey
    language: str
    source: str
    port: int
    relay: bool
    deadline: float
    status: str
    native_message: str
    source_messages: tuple[str, ...] = ()

    @classmethod
    def from_row(cls, row: sqlite3.Row, source_messages: tuple[str, ...] = ()) -> Job:
        return cls(row["ref"], WorkspaceKey(*json.loads(row["owner"])), row["language"], row["source"],
                   row["port"], bool(row["relay"]), row["deadline"], row["status"], row["native_message"], source_messages)


class WorkspaceStore:
    def __init__(self, root: Path, capacity: int, retention_days: int) -> None:
        self.root = root
        self.path = root / "state.sqlite3"
        self.capacity = capacity
        self.retention = retention_days * 86400
        self.owner_lock: sqlite3.Connection | None = None

    def acquire(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = sqlite3.connect(self.root / "worker.sqlite3", timeout=0, check_same_thread=False)
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            lock.close()
            raise WorkspaceError("Another Bot process owns this workspace state") from None
        self.owner_lock = lock

    def release(self) -> None:
        if self.owner_lock is not None:
            self.owner_lock.close()
            self.owner_lock = None

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=3)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def initialize(self) -> str:
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS namespaces (id TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS workspaces (
                owner TEXT PRIMARY KEY, files TEXT NOT NULL DEFAULT '{}', touched REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                ref TEXT PRIMARY KEY, owner TEXT NOT NULL, language TEXT NOT NULL, source TEXT NOT NULL,
                port INTEGER NOT NULL, relay INTEGER NOT NULL, deadline REAL NOT NULL, status TEXT NOT NULL,
                native_message TEXT NOT NULL, notice TEXT NOT NULL, created REAL NOT NULL, touched REAL NOT NULL,
                result TEXT NOT NULL DEFAULT '{}'
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS workspace_jobs_pending ON jobs(status, created)")
            db.execute("CREATE INDEX IF NOT EXISTS workspace_jobs_owner ON jobs(owner, status)")
            db.execute("""CREATE TABLE IF NOT EXISTS workspace_events (
                seq INTEGER PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(ref) ON DELETE CASCADE,
                event TEXT NOT NULL, at REAL NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS workspace_events_job ON workspace_events(job, seq)")
            db.execute("""CREATE TABLE IF NOT EXISTS workspace_sources (
                native_message TEXT NOT NULL, job TEXT NOT NULL REFERENCES jobs(ref) ON DELETE CASCADE,
                PRIMARY KEY(native_message, job)
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS workspace_sources_job ON workspace_sources(job)")
            row = db.execute("SELECT id FROM namespaces").fetchone()
            if row is not None:
                return row["id"]
            namespace = token_hex(16)
            db.execute("INSERT INTO namespaces VALUES (?)", (namespace,))
            return namespace

    @staticmethod
    def _event(db: sqlite3.Connection, ref: str, event: str, at: float) -> None:
        db.execute("INSERT INTO workspace_events(job,event,at) VALUES(?,?,?)", (ref, event, at))

    def _prune(self, db: sqlite3.Connection, at: float) -> None:
        db.execute("DELETE FROM jobs WHERE status IN (?,?,?,?,?) AND notice NOT IN ('pending','started') AND touched < ?",
                   (*_TERMINAL, at - self.retention))
        db.execute("""DELETE FROM workspaces WHERE touched < ? AND NOT EXISTS (
            SELECT 1 FROM jobs WHERE jobs.owner=workspaces.owner AND status IN (?,?,?)
        )""", (at - self.retention, *_ACTIVE))

    def prune(self) -> None:
        with self._transaction() as db:
            self._prune(db, time())

    def recover(self) -> None:
        at = time()
        with self._transaction() as db:
            for row in db.execute("SELECT ref, deadline FROM jobs WHERE status IN (?,?,?)", _ACTIVE).fetchall():
                self._settle(db, row["ref"], "timed_out" if row["deadline"] <= at else "interrupted", {}, at)
            for row in db.execute("SELECT ref, notice FROM jobs WHERE notice IN ('pending','started')").fetchall():
                self._notice(db, row["ref"], row["notice"], "unknown" if row["notice"] == "started" else "suppressed", at)
            self._prune(db, at)

    @staticmethod
    def _touch(db: sqlite3.Connection, owner: str, at: float) -> None:
        if db.execute("SELECT 1 FROM workspaces WHERE owner=?", (owner,)).fetchone() is None:
            if db.execute("SELECT count(*) FROM workspaces").fetchone()[0] >= _MAX_TOPICS:
                raise WorkspaceError("The workspace storage quota is exhausted")
        db.execute("""INSERT INTO workspaces(owner,touched) VALUES(?,?)
                   ON CONFLICT(owner) DO UPDATE SET touched=excluded.touched""", (owner, at))

    @staticmethod
    def _require_idle(db: sqlite3.Connection, owner: str) -> None:
        if db.execute("SELECT 1 FROM jobs WHERE owner=? AND status IN (?,?,?)", (owner, *_ACTIVE)).fetchone():
            raise WorkspaceError("This topic already has an unfinished workspace job")

    def submit(self, owner: WorkspaceKey, language: str, source: str, port: int, use_relay: bool, timeout: int,
               native_message: str, notify: bool, pending: int, source_messages: tuple[str, ...] = ()) -> str:
        at = time()
        key = owner.packed()
        with self._transaction() as db:
            self._prune(db, at)
            self._require_idle(db, key)
            if db.execute("SELECT count(*) FROM jobs WHERE status IN (?,?,?)", _ACTIVE).fetchone()[0] >= pending:
                raise WorkspaceError("The workspace job queue is full")
            excess = db.execute("SELECT count(*) FROM jobs").fetchone()[0] - _MAX_JOBS + 1
            if excess > 0:
                db.execute("""DELETE FROM jobs WHERE ref IN (
                    SELECT ref FROM jobs WHERE status IN (?,?,?,?,?) AND notice NOT IN ('pending','started')
                    ORDER BY touched LIMIT ?
                )""", (*_TERMINAL, excess))
            self._touch(db, key, at)
            ref = f"job_{token_hex(16)}"
            db.execute("""INSERT INTO jobs(ref,owner,language,source,port,relay,deadline,status,native_message,notice,
                        created,touched) VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?)""",
                       (ref, key, language, source, port, use_relay, at + timeout, native_message,
                        "pending" if notify else "none", at, at))
            db.executemany("INSERT INTO workspace_sources VALUES (?,?)",
                           ((message, ref) for message in dict.fromkeys((native_message, *source_messages))))
            self._event(db, ref, "queued", at)
            return ref

    def upload(self, owner: WorkspaceKey, path: str, data: bytes) -> None:
        at = time()
        key = owner.packed()
        with self._transaction() as db:
            self._prune(db, at)
            self._require_idle(db, key)
            self._touch(db, key, at)
            files = json.loads(db.execute("SELECT files FROM workspaces WHERE owner=?", (key,)).fetchone()[0])
            files[path] = encode(data)
            try:
                validate_files(files, self.capacity)
            except ValueError:
                raise WorkspaceError("Files exceed the workspace quota or conflict with an existing path") from None
            db.execute("UPDATE workspaces SET files=? WHERE owner=?", (json.dumps(files), key))

    def source_files(self, owner: WorkspaceKey, paths: list[str]) -> list[dict[str, str]]:
        with self._transaction() as db:
            row = db.execute("SELECT files FROM workspaces WHERE owner=?", (owner.packed(),)).fetchone()
            files = json.loads(row["files"]) if row is not None else {}
        if not all(path in files for path in paths):
            raise WorkspaceError("A selected file is unavailable in your current topic")
        if sum(len(files[path]) for path in paths) > 32768:
            raise WorkspaceError("Select a smaller batch of static workspace files")
        return [{"path": path, "encoding": "base64", "content": files[path]} for path in paths]

    def claim(self) -> tuple[Job, dict[str, str]] | None:
        at = time()
        with self._transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE status='queued' AND deadline>? ORDER BY created LIMIT 1",
                             (at,)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET status='starting',touched=? WHERE ref=?", (at, row["ref"]))
            self._event(db, row["ref"], "starting", at)
            files = json.loads(db.execute("SELECT files FROM workspaces WHERE owner=?", (row["owner"],)).fetchone()[0])
            return Job.from_row(row), files

    def started(self, ref: str) -> bool:
        at = time()
        with self._transaction() as db:
            if not db.execute("UPDATE jobs SET status='running',touched=? WHERE ref=? AND status='starting' AND deadline>?",
                              (at, ref, at)).rowcount:
                return False
            self._event(db, ref, "running", at)
            return True

    def expired(self) -> list[str]:
        at = time()
        with self._transaction() as db:
            rows = db.execute("SELECT ref FROM jobs WHERE status='queued' AND deadline<=?", (at,)).fetchall()
            for row in rows:
                self._settle(db, row["ref"], "timed_out", {}, at)
            return [row["ref"] for row in rows]

    def _settle(self, db: sqlite3.Connection, ref: str, status: str, report: dict[str, Any], at: float) -> None:
        db.execute("UPDATE jobs SET status=?,touched=?,source='',result=? WHERE ref=?", (status, at, json.dumps(report), ref))
        self._event(db, ref, status, at)
        if status in {"cancelled", "interrupted"}:
            self._notice(db, ref, "pending", "suppressed", at)

    def settle(self, ref: str, status: str, report: dict[str, Any], files: dict[str, str] | None = None) -> None:
        at = time()
        with self._transaction() as db:
            row = db.execute("SELECT status,owner,deadline FROM jobs WHERE ref=?", (ref,)).fetchone()
            if row["status"] not in _ACTIVE:
                return
            if at >= row["deadline"] and status != "interrupted":
                status, report, files = "timed_out", {}, None
            self._settle(db, ref, status, report, at)
            if files is not None:
                db.execute("UPDATE workspaces SET files=?,touched=? WHERE owner=?", (json.dumps(files), at, row["owner"]))

    def _owned(self, db: sqlite3.Connection, owner: WorkspaceKey, ref: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM jobs WHERE ref=? AND owner=?", (ref, owner.packed())).fetchone()
        if row is None:
            raise WorkspaceError("This workspace job is unavailable in your current topic")
        return row

    def status(self, owner: WorkspaceKey, ref: str) -> dict[str, Any]:
        with self._transaction() as db:
            row = self._owned(db, owner, ref)
            events = db.execute("SELECT event,at FROM workspace_events WHERE job=? ORDER BY seq", (ref,)).fetchall()
            return {"job_ref": ref, "status": row["status"], "deadline": row["deadline"], "notice": row["notice"],
                    "result": json.loads(row["result"]), "events": [dict(event) for event in events]}

    def recent(self, owner: WorkspaceKey) -> list[dict[str, Any]]:
        with self._transaction() as db:
            rows = db.execute("SELECT ref AS job_ref,status,deadline,notice FROM jobs WHERE owner=? ORDER BY created DESC LIMIT 10",
                              (owner.packed(),)).fetchall()
            return [dict(row) for row in rows]

    def cancel(self, owner: WorkspaceKey, ref: str) -> str:
        at = time()
        with self._transaction() as db:
            row = self._owned(db, owner, ref)
            if row["status"] not in _ACTIVE:
                return row["status"]
            self._settle(db, ref, "timed_out" if row["deadline"] <= at else "cancelled", {}, at)
            return "timed_out" if row["deadline"] <= at else "cancelled"

    def withdraw(self, platform: str, account: str, channel: str, message: str) -> list[str]:
        at = time()
        affected = []
        with self._transaction() as db:
            rows = db.execute("""SELECT jobs.* FROM workspace_sources JOIN jobs ON jobs.ref=workspace_sources.job
                WHERE workspace_sources.native_message=? AND (status IN (?,?,?) OR notice IN ('pending','started'))
            """, (message, *_ACTIVE)).fetchall()
            for row in rows:
                job = Job.from_row(row)
                if (job.owner.platform, job.owner.account, job.owner.channel) == (platform, account, channel):
                    affected.append(job.ref)
                    if job.status in _ACTIVE:
                        self._settle(db, job.ref, "cancelled", {}, at)
                    self._notice(db, job.ref, "pending", "suppressed", at)
            return affected

    def owned_job(self, owner: WorkspaceKey, ref: str) -> Job:
        with self._transaction() as db:
            return Job.from_row(self._owned(db, owner, ref))

    def notice_job(self, ref: str) -> Job | None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE ref=? AND notice='pending' AND status IN ('succeeded','failed','timed_out')",
                             (ref,)).fetchone()
            if row is None:
                return None
            sources = db.execute("SELECT native_message FROM workspace_sources WHERE job=?", (ref,))
            return Job.from_row(row, tuple(item["native_message"] for item in sources))

    @staticmethod
    def _notice(db: sqlite3.Connection, ref: str, expected: str, status: str, at: float) -> bool:
        if not db.execute("UPDATE jobs SET notice=?,touched=? WHERE ref=? AND notice=?", (status, at, ref, expected)).rowcount:
            return False
        WorkspaceStore._event(db, ref, f"notice_{status}", at)
        return True

    def notice(self, ref: str, expected: str, status: str) -> bool:
        with self._transaction() as db:
            return self._notice(db, ref, expected, status, time())

    def event(self, ref: str, event: str) -> None:
        with self._transaction() as db:
            self._event(db, ref, event, time())
