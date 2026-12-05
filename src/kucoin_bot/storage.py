"""Transactional account journal and a local-filesystem single-writer lease.

Financial records and signal identities are retained. High-frequency scan/health
events are bounded; scanning is not allowed to grow the journal indefinitely.
No API credentials belong in this database.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator

from kucoin_bot.domain import dec, now_ms, primitive


SCHEMA_VERSION = 1
TRANSIENT_EVENTS_LIMIT = 2000
TRANSIENT_EVENT_KINDS = ("scan", "heartbeat", "quote", "market_data_failure", "scan_failure")
MAX_PAYLOAD_BYTES = 2_000_000


class OwnershipError(RuntimeError):
    """Another process already owns this account's writer lease."""


class PersistenceError(RuntimeError):
    """Persistence outcome is unsafe; stop the account writer and reconcile."""


def _encoded(value: Any) -> str:
    def inspect(item):
        if isinstance(item, dict):
            for key, val in item.items():
                clean = str(key).lower().replace("-", "_")
                if clean in {
                    "secret",
                    "api_secret",
                    "api_key",
                    "apikey",
                    "password",
                    "passphrase",
                    "api_passphrase",
                    "token",
                    "authorization",
                    "kc_api_key",
                    "kc_api_sign",
                    "kc_api_passphrase",
                }:
                    raise ValueError("Credentials must not be persisted in the journal")
                inspect(val)
        elif isinstance(item, (tuple, list)):
            for val in item:
                inspect(val)

    clean = primitive(value)
    inspect(clean)
    payload = json.dumps(clean, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(payload.encode()) > MAX_PAYLOAD_BYTES:
        raise ValueError("Journal payload exceeds the bounded record size")
    return payload


class _Lease:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise OwnershipError(
                "Another process owns this account. Stop it before starting a second writer."
            ) from exc
        self.handle = handle

    def release(self):
        if self.handle is None:
            return
        try:
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None


class Journal:
    """One explicit paper/live account inside a versioned SQLite database.

    Opening read-only never creates a directory, database, schema or account. Writer
    leases require a local filesystem with functioning OS locks; network shares are
    not supported. A transaction failure fences the writer until it is reopened.
    """

    def __init__(
        self,
        path: str | Path,
        account: str = "paper",
        initial_equity=10000,
        read_only: bool = False,
        acquire_lock: bool = True,
    ):
        if not re.fullmatch(r"(?:paper|live)(?:[-_][A-Za-z0-9_-]{1,48})?", account):
            raise ValueError("Account must be explicitly namespaced paper or live")
        if not read_only and not acquire_lock:
            raise ValueError("Writable accounts require an exclusive writer lease")
        initial = dec(initial_equity)
        if initial <= 0:
            raise ValueError("Initial equity must be positive")
        self.path = Path(path).expanduser().resolve()
        self.account = account
        self.read_only = read_only
        self._mutex = threading.RLock()
        self._lease = _Lease(self.path.with_name(self.path.name + f".{account}.lock"))
        self._closed = False
        self._broken = False
        self._in_transaction = False
        self.connection = None
        if read_only and not self.path.is_file():
            raise FileNotFoundError(f"No journal exists at {self.path}")
        try:
            if not read_only:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._lease.acquire()
            self.connection = sqlite3.connect(
                self.path.as_uri() + "?mode=ro" if read_only else str(self.path),
                uri=read_only,
                isolation_level=None,
                check_same_thread=False,
                timeout=10,
            )
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA busy_timeout=10000")
            self.connection.execute("PRAGMA foreign_keys=ON")
            if read_only:
                self.connection.execute("PRAGMA query_only=ON")
                self._verify_schema()
                if (
                    self.connection.execute("SELECT 1 FROM accounts WHERE account=?", (account,)).fetchone()
                    is None
                ):
                    raise ValueError(f"Account {account} does not exist")
            else:
                existing = self.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
                ).fetchone()
                if existing:
                    # Reject a legacy database before changing even its journal
                    # mode. Opening a foreign ledger is not an implicit upgrade.
                    self._verify_schema()
                self.connection.execute("PRAGMA journal_mode=WAL")
                self.connection.execute("PRAGMA synchronous=FULL")
                self._initialize(initial)
        except Exception:
            if self.connection is not None:
                self.connection.close()
            self._lease.release()
            raise

    def _verify_schema(self):
        try:
            rows = self.connection.execute("SELECT version FROM schema_version").fetchall()
        except sqlite3.DatabaseError as exc:
            raise ValueError(
                "This is not a KuCoin Futures journal; legacy databases are never imported automatically"
            ) from exc
        if len(rows) != 1 or rows[0][0] != SCHEMA_VERSION:
            raise ValueError("Unsupported journal schema version")

    def _initialize(self, initial):
        existing = self.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if existing:
            self._verify_schema()
        else:
            self.connection.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE schema_version(version INTEGER NOT NULL);
                INSERT INTO schema_version VALUES(1);
                CREATE TABLE accounts(
                    account TEXT PRIMARY KEY, cash TEXT NOT NULL, initial_equity TEXT NOT NULL,
                    daily_start_equity TEXT NOT NULL, peak_equity TEXT NOT NULL, day_utc TEXT NOT NULL,
                    halted INTEGER NOT NULL DEFAULT 0, halt_reason TEXT NOT NULL DEFAULT '',
                    reconciliation_required INTEGER NOT NULL DEFAULT 0, created_ms INTEGER NOT NULL
                );
                CREATE TABLE state(account TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL,
                    updated_ms INTEGER NOT NULL, PRIMARY KEY(account,key),
                    FOREIGN KEY(account) REFERENCES accounts(account));
                CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL,
                    event_id TEXT, kind TEXT NOT NULL, at_ms INTEGER NOT NULL, payload TEXT NOT NULL,
                    UNIQUE(account,event_id), FOREIGN KEY(account) REFERENCES accounts(account));
                CREATE INDEX events_by_account ON events(account,id DESC);
                CREATE TABLE positions(account TEXT NOT NULL,symbol TEXT NOT NULL,plan_id TEXT NOT NULL,
                    payload TEXT NOT NULL,PRIMARY KEY(account,symbol),UNIQUE(account,plan_id),
                    FOREIGN KEY(account) REFERENCES accounts(account));
                CREATE TABLE pending(account TEXT NOT NULL,symbol TEXT NOT NULL,plan_id TEXT NOT NULL,
                    payload TEXT NOT NULL,PRIMARY KEY(account,symbol),UNIQUE(account,plan_id),
                    FOREIGN KEY(account) REFERENCES accounts(account));
                CREATE TABLE trades(account TEXT NOT NULL,trade_id TEXT NOT NULL,closed_ms INTEGER NOT NULL,
                    payload TEXT NOT NULL,PRIMARY KEY(account,trade_id),FOREIGN KEY(account) REFERENCES accounts(account));
                CREATE INDEX trades_by_account ON trades(account,closed_ms DESC);
                CREATE TABLE seen_signals(account TEXT NOT NULL,signal_id TEXT NOT NULL,plan_id TEXT NOT NULL,
                    status TEXT NOT NULL,at_ms INTEGER NOT NULL,PRIMARY KEY(account,signal_id),
                    FOREIGN KEY(account) REFERENCES accounts(account));
                COMMIT;
            """)
        at = now_ms()
        day = datetime.fromtimestamp(at / 1000, timezone.utc).date().isoformat()
        with self.transaction() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO accounts
                (account,cash,initial_equity,daily_start_equity,peak_equity,day_utc,created_ms)
                VALUES(?,?,?,?,?,?,?)""",
                (self.account, str(initial), str(initial), str(initial), str(initial), day, at),
            )

    def _writable(self):
        if self.read_only:
            raise PermissionError("This journal was opened read-only")
        if self._closed or self._broken:
            raise PersistenceError(
                "Journal writer is closed or fenced; reopen and reconcile before continuing"
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._writable()
        with self._mutex:
            if self._in_transaction:
                raise RuntimeError("Nested journal transactions are not permitted")
            self._in_transaction = True
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                yield self.connection
                self.connection.execute("COMMIT")
            except BaseException as exc:
                try:
                    self.connection.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                if isinstance(exc, sqlite3.DatabaseError):
                    self._broken = True
                    raise PersistenceError(
                        "Account persistence failed; writer fenced to prevent ambiguous continuation"
                    ) from exc
                raise
            finally:
                self._in_transaction = False

    def _rows(self, sql, parameters=()):
        if self._closed:
            raise PersistenceError("Journal is closed")
        with self._mutex:
            return self.connection.execute(sql, parameters).fetchall()

    def get(self, key: str, default=None):
        rows = self._rows("SELECT payload FROM state WHERE account=? AND key=?", (self.account, key))
        return json.loads(rows[0][0]) if rows else default

    state = get

    def _set(self, conn, key, value, at_ms):
        if not key or len(key) > 200:
            raise ValueError("Invalid state key")
        encoded = _encoded(value)
        if key.startswith("execution:archive:"):
            existing = conn.execute(
                "SELECT payload FROM state WHERE account=? AND key=?", (self.account, key)
            ).fetchone()
            if existing is not None:
                if existing[0] != encoded:
                    raise ValueError("A completed execution archive is immutable")
                return  # An identical replay cannot alter its original archive time.
        conn.execute(
            """INSERT INTO state(account,key,payload,updated_ms) VALUES(?,?,?,?)
            ON CONFLICT(account,key) DO UPDATE SET payload=excluded.payload,updated_ms=excluded.updated_ms""",
            (self.account, key, encoded, int(at_ms)),
        )

    def set(self, key: str, value, at_ms: int | None = None):
        with self.transaction() as conn:
            self._set(conn, key, value, at_ms if at_ms is not None else now_ms())

    set_state = set

    def _event(self, conn, kind, payload, at_ms, event_id=None) -> bool:
        if not kind or len(kind) > 100:
            raise ValueError("Invalid event kind")
        if event_id is not None and (not isinstance(event_id, str) or not event_id or len(event_id) > 256):
            raise ValueError("Invalid bounded event identity")
        encoded = _encoded(payload)
        if event_id is not None:
            existing = conn.execute(
                "SELECT kind,payload FROM events WHERE account=? AND event_id=?", (self.account, event_id)
            ).fetchone()
            if existing:
                if existing["kind"] != kind or existing["payload"] != encoded:
                    raise ValueError("Event identity reused with different content")
                return False
        conn.execute(
            "INSERT INTO events(account,event_id,kind,at_ms,payload) VALUES(?,?,?,?,?)",
            (self.account, event_id, kind, int(at_ms), encoded),
        )
        if kind in TRANSIENT_EVENT_KINDS:
            placeholders = ",".join("?" for _ in TRANSIENT_EVENT_KINDS)
            conn.execute(
                f"""DELETE FROM events WHERE account=? AND kind IN ({placeholders})
                AND id NOT IN (SELECT id FROM events WHERE account=? AND kind IN ({placeholders})
                ORDER BY id DESC LIMIT ?)""",
                (
                    self.account,
                    *TRANSIENT_EVENT_KINDS,
                    self.account,
                    *TRANSIENT_EVENT_KINDS,
                    TRANSIENT_EVENTS_LIMIT,
                ),
            )
        return True

    def event(self, kind: str, payload, at_ms: int | None = None, event_id: str | None = None) -> bool:
        with self.transaction() as conn:
            return self._event(conn, kind, payload, at_ms if at_ms is not None else now_ms(), event_id)

    def transition(self, key, value, kind, payload, at_ms, event_id=None, *, immutable_state=None):
        """Atomically commit active state, its audit event and an optional archive.

        Execution archive keys are write-once through the journal API. A conflict
        rolls back the event and active-state update as well as the archive write.
        """
        with self.transaction() as conn:
            if self._event(conn, kind, payload, at_ms, event_id):
                self._set(conn, key, value, at_ms)
                if immutable_state is not None:
                    archive_key, archive_value = immutable_state
                    if not archive_key.startswith("execution:archive:"):
                        raise ValueError("Immutable state requires an execution archive key")
                    self._set(conn, archive_key, archive_value, at_ms)
                return True
            return False

    def execution_history(self, limit: int = 100, *, before: dict | None = None) -> dict:
        """Return immutable terminal execution snapshots, newest first.

        Pass the returned ``next_cursor`` back as ``before`` for stable pagination.
        The timestamp/plan-ID pair handles multiple archives at the same timestamp.
        This is evidence of order lifecycle, not a net fee/funding P&L ledger.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("Execution history limit must be between one and 1000")
        prefix = "execution:archive:"
        conditions = "account=? AND key>=? AND key<?"
        parameters: list = [self.account, prefix, prefix + "\uffff"]
        if before is not None:
            if not isinstance(before, dict) or set(before) != {"archived_ms", "plan_id"}:
                raise ValueError("Invalid execution history cursor")
            at, plan_id = before["archived_ms"], before["plan_id"]
            if (
                isinstance(at, bool)
                or not isinstance(at, int)
                or at < 0
                or not isinstance(plan_id, str)
                or not plan_id
                or len(plan_id) > 160
            ):
                raise ValueError("Invalid execution history cursor")
            conditions += " AND (updated_ms<? OR (updated_ms=? AND key<?))"
            parameters.extend([at, at, prefix + plan_id])
        rows = self._rows(
            f"SELECT key,payload,updated_ms FROM state WHERE {conditions} ORDER BY updated_ms DESC,key DESC LIMIT ?",
            (*parameters, limit + 1),
        )
        items = [
            {
                "plan_id": row["key"][len(prefix) :],
                "archived_ms": row["updated_ms"],
                "execution": json.loads(row["payload"]),
            }
            for row in rows[:limit]
        ]
        cursor = (
            {"archived_ms": items[-1]["archived_ms"], "plan_id": items[-1]["plan_id"]}
            if len(rows) > limit
            else None
        )
        return {"items": items, "next_cursor": cursor}

    def record_scan(self, payload, at_ms=None):
        at = at_ms if at_ms is not None else now_ms()
        self.transition("latest_scan", payload, "scan", payload, at)

    def account_state(self) -> dict:
        return dict(self._rows("SELECT * FROM accounts WHERE account=?", (self.account,))[0])

    def positions(self) -> list[dict]:
        return [
            json.loads(row[0])
            for row in self._rows(
                "SELECT payload FROM positions WHERE account=? ORDER BY symbol", (self.account,)
            )
        ]

    def pending(self) -> list[dict]:
        return [
            json.loads(row[0])
            for row in self._rows(
                "SELECT payload FROM pending WHERE account=? ORDER BY symbol", (self.account,)
            )
        ]

    def trades(self, limit: int = 200) -> list[dict]:
        limit = max(1, min(int(limit), 10000))
        return [
            json.loads(row[0])
            for row in self._rows(
                "SELECT payload FROM trades WHERE account=? ORDER BY closed_ms DESC LIMIT ?",
                (self.account, limit),
            )
        ]

    def events(self, limit: int = 200) -> list[dict]:
        limit = max(1, min(int(limit), 10000))
        return [
            dict(row) | {"payload": json.loads(row["payload"])}
            for row in self._rows(
                "SELECT id,event_id,kind,at_ms,payload FROM events WHERE account=? ORDER BY id DESC LIMIT ?",
                (self.account, limit),
            )
        ]

    def halt(self, reason: str, at_ms: int | None = None):
        if not reason.strip():
            raise ValueError("A halt reason is required")
        at = at_ms if at_ms is not None else now_ms()
        with self.transaction() as conn:
            conn.execute("UPDATE accounts SET halted=1,halt_reason=? WHERE account=?", (reason, self.account))
            self._event(conn, "halt", {"reason": reason}, at)

    def resume(self, reason: str, at_ms: int | None = None):
        if not reason.strip():
            raise ValueError("A recorded resume reason is required")
        at = at_ms if at_ms is not None else now_ms()
        with self.transaction() as conn:
            account = conn.execute(
                "SELECT reconciliation_required FROM accounts WHERE account=?", (self.account,)
            ).fetchone()
            if account[0]:
                raise ValueError("Monitoring gaps require an explicit reconciliation acknowledgement")
            conn.execute("UPDATE accounts SET halted=0,halt_reason='' WHERE account=?", (self.account,))
            self._event(conn, "resume", {"reason": reason}, at)

    def status(self) -> dict:
        return {
            "account": self.account_state(),
            "positions": self.positions(),
            "pending": self.pending(),
            "trades": self.trades(),
            "latest_scan": self.get("latest_scan"),
            "health": self.get("health", {}),
            "schema_version": SCHEMA_VERSION,
            "read_only": self.read_only,
            "writer_owned": not self.read_only and not self._closed and not self._broken,
        }

    def backup(self, destination: str | Path) -> dict:
        destination = Path(destination).expanduser().resolve()
        if destination == self.path or destination.exists():
            raise ValueError("Backup requires a new destination distinct from the active journal")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".partial")
        if temporary.exists():
            raise ValueError("An incomplete backup already exists at the destination")
        from hashlib import file_digest

        try:
            with self._mutex:
                target = sqlite3.connect(temporary)
                try:
                    self.connection.backup(target)
                    if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise PersistenceError("Backup integrity verification failed")
                    versions = target.execute("SELECT version FROM schema_version").fetchall()
                    own_account = target.execute(
                        "SELECT COUNT(*) FROM accounts WHERE account=?", (self.account,)
                    ).fetchone()[0]
                    if versions != [(SCHEMA_VERSION,)] or own_account != 1:
                        raise PersistenceError("Backup schema/account verification failed")
                finally:
                    # A SQLite connection context manager does not close it;
                    # release its handle before the atomic rename on Windows.
                    target.close()
            with temporary.open("r+b") as handle:
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(destination)
            if os.name != "nt":
                directory = os.open(destination.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        with destination.open("rb") as handle:
            digest = file_digest(handle, "sha256").hexdigest()
        return {
            "path": str(destination),
            "sha256": digest,
            "integrity": "ok",
            "schema_version": SCHEMA_VERSION,
        }

    def close(self):
        if self._closed:
            return
        with self._mutex:
            if self.connection is not None:
                self.connection.close()
            self._lease.release()
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def read_status(path: str | Path, account: str = "paper") -> dict:
    with Journal(path, account=account, read_only=True) as journal:
        return journal.status()
