import os
import sqlite3
import subprocess
import sys

import pytest

from kucoin_bot.storage import Journal, OwnershipError, PersistenceError, read_status


def test_readonly_status_never_creates_database_or_parent(tmp_path):
    path = tmp_path / "absent" / "journal.db"
    with pytest.raises(FileNotFoundError):
        read_status(path)
    assert not path.parent.exists()


def test_database_namespaces_accounts_and_lease(tmp_path):
    path = tmp_path / "journal.db"
    with Journal(path) as paper:
        paper.set("working", 12)
        with pytest.raises(OwnershipError):
            Journal(path)
        with Journal(path, account="live") as live:
            assert live.get("working") is None
            live.set("working", 24)
        with Journal(path, read_only=True) as reader:
            assert reader.get("working") == 12
            assert reader.status()["writer_owned"] is False
            with pytest.raises(PermissionError):
                reader.set("working", 99)
    with Journal(path) as recovered:
        assert recovered.get("working") == 12
    with pytest.raises(ValueError, match="lease"):
        Journal(path, acquire_lock=False)


def test_child_process_cannot_acquire_same_writer(tmp_path):
    path = tmp_path / "journal.db"
    code = "from kucoin_bot.storage import Journal,OwnershipError\nimport sys\ntry: Journal(sys.argv[1])\nexcept OwnershipError: raise SystemExit(17)\n"
    with Journal(path):
        environment = os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)}
        result = subprocess.run(
            [sys.executable, "-c", code, str(path)], env=environment, capture_output=True, text=True
        )
    assert result.returncode == 17, result.stderr


def test_transaction_failure_rolls_back_all_mutations(tmp_path):
    with Journal(tmp_path / "journal.db") as journal:
        with pytest.raises(RuntimeError, match="abort"):
            with journal.transaction() as conn:
                journal._set(conn, "candidate", {"value": 1}, 5)
                conn.execute("UPDATE accounts SET cash='1' WHERE account='paper'")
                raise RuntimeError("abort")
        assert journal.get("candidate") is None
        assert journal.account_state()["cash"] == "10000"
        journal.set("healthy", True)


def test_sql_failure_fences_writer_for_reconciliation(tmp_path):
    with Journal(tmp_path / "journal.db") as journal:
        with pytest.raises(PersistenceError, match="fenced"):
            with journal.transaction() as conn:
                conn.execute("SELECT * FROM missing_table")
        with pytest.raises(PersistenceError):
            journal.set("continue", True)


def test_atomic_transition_is_idempotent_but_rejects_collision(tmp_path):
    with Journal(tmp_path / "journal.db") as journal:
        assert journal.transition("intent:1", {"state": "SUBMITTING"}, "intent", {"id": "1"}, 1, "event:1")
        assert not journal.transition("intent:1", {"state": "UNSAFE"}, "intent", {"id": "1"}, 2, "event:1")
        assert journal.get("intent:1")["state"] == "SUBMITTING"
        with pytest.raises(ValueError, match="different content"):
            journal.event("intent", {"id": "2"}, 3, "event:1")
        assert len(journal.events()) == 1


@pytest.mark.parametrize(
    "payload", [{"api_key": "key"}, {"nested": [{"passphrase": "secret"}]}, {"Authorization": "Bearer x"}]
)
def test_credentials_cannot_enter_state_or_events(tmp_path, payload):
    with Journal(tmp_path / "journal.db") as journal:
        with pytest.raises(ValueError, match="Credentials"):
            journal.set("bad", payload)
        with pytest.raises(ValueError, match="Credentials"):
            journal.event("bad", payload)
        assert journal.get("bad") is None
        assert journal.events() == []


def test_backup_contains_committed_wal_and_is_verified(tmp_path):
    path = tmp_path / "journal.db"
    destination = tmp_path / "backups" / "snapshot.db"
    with Journal(path) as journal:
        journal.set("proof", {"serial": 42})
        receipt = journal.backup(destination)
        assert receipt["integrity"] == "ok"
        assert len(receipt["sha256"]) == 64
        with pytest.raises(ValueError, match="new destination"):
            journal.backup(destination)
    with Journal(destination, read_only=True) as restored:
        assert restored.get("proof") == {"serial": 42}


def test_legacy_and_newer_schema_are_not_imported(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE old_positions(id INTEGER)")
        original_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    with pytest.raises(ValueError, match="legacy"):
        Journal(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == original_mode
        assert conn.execute("SELECT COUNT(*) FROM old_positions").fetchone()[0] == 0
    path2 = tmp_path / "future.db"
    with Journal(path2):
        pass
    with sqlite3.connect(path2) as conn:
        conn.execute("UPDATE schema_version SET version=99")
    with pytest.raises(ValueError, match="Unsupported"):
        Journal(path2)


def test_retention_bounds_scan_events_but_keeps_financial_events(tmp_path, monkeypatch):
    import kucoin_bot.storage as storage

    monkeypatch.setattr(storage, "TRANSIENT_EVENTS_LIMIT", 3)
    with Journal(tmp_path / "journal.db") as journal:
        journal.event("paper_fill", {"id": "kept"}, 0, "financial:1")
        for i in range(10):
            journal.record_scan({"cycle": i}, i + 1)
        assert len(journal.events()) == 4
        assert journal.get("latest_scan") == {"cycle": 9}
        assert any(e["kind"] == "paper_fill" for e in journal.events())
        for i in range(10):
            journal.event("market_data_failure" if i % 2 else "scan_failure", {"error": "offline"}, i + 20)
        assert len(journal.events()) == 4
        assert any(e["kind"] == "paper_fill" for e in journal.events())


def test_state_payload_and_account_names_are_bounded(tmp_path):
    with pytest.raises(ValueError, match="namespaced"):
        Journal(tmp_path / "journal.db", account="spot")
    with Journal(tmp_path / "journal.db") as journal:
        with pytest.raises(ValueError, match="bounded"):
            journal.set("large", "x" * 2_000_001)
        with pytest.raises(ValueError, match="bounded"):
            journal.event("heartbeat", {}, event_id="x" * 257)
