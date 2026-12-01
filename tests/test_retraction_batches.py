"""Tests for withdrawal batches and the landing-order audit flow.

The core problem these guard against: ordering withdrawals by their wall-clock
``closed_at`` breaks when two withdrawals land in the same millisecond or the
referee machine's clock is wound backwards.  Batches therefore carry an
AUTOINCREMENT id that records the actual landing order, independent of any
timestamp.
"""

import os
import sqlite3
import tempfile

import pytest
from fastapi.testclient import TestClient

import app.service as service_module
from app.db import Database
from app.main import create_app


@pytest.fixture()
def db_path():
    return os.path.join(tempfile.mkdtemp(), "relay.db")


@pytest.fixture()
def client(db_path):
    app = create_app(db_path)
    with TestClient(app) as c:
        yield c


def put_sync(client, *points):
    return client.put(
        "/api/sync-points",
        json={
            "sync_points": [
                {"a_from_ms": a_from, "a_to_ms": a_to, "b_ms": b}
                for a_from, a_to, b in points
            ]
        },
    )


def make_handover(client, zone_from, zone_to, b_ms, label="交接"):
    return client.post(
        "/api/handovers",
        json={
            "label": label,
            "zone_a_from_ms": zone_from,
            "zone_a_to_ms": zone_to,
            "handover_b_ms": b_ms,
        },
    )


def publish(client, handover_id):
    return client.post(f"/api/handovers/{handover_id}/publication")


def retract(client, handover_id, reason=""):
    return client.post(
        f"/api/handovers/{handover_id}/publication/retraction",
        json={"reason": reason},
    )


def flow(client):
    return client.get("/api/publications/retractions").json()


def publish_two_active(client):
    """Create two handovers whose verdicts the same correction withdraws."""
    put_sync(client, (1000, 1010, 5000), (2000, 2010, 6000))  # delta [3990,4000]
    make_handover(client, 1470, 1480, 5470, label="交接一")
    make_handover(client, 1470, 1480, 5470, label="交接二")
    assert publish(client, 1).status_code == 201
    assert publish(client, 2).status_code == 201


class FrozenClock:
    """Force every service timestamp to one value for a stretch of the test."""

    def __init__(self, monkeypatch, value: str) -> None:
        self.value = value
        self._monkeypatch = monkeypatch

    def freeze(self) -> None:
        self._monkeypatch.setattr(service_module, "utc_now", lambda: self.value)


# ------------------------------------------------------------- batch identity


def test_manual_retraction_opens_its_own_batch(client):
    put_sync(client, (1000, 1010, 5000))
    make_handover(client, 1470, 1480, 5470)
    publish(client, 1)
    r = retract(client, 1, reason="裁判复核")
    assert r.status_code == 200, r.text
    body = r.json()
    batch_id = body["retraction_batch_id"]
    assert isinstance(batch_id, int)

    data = flow(client)
    assert len(data["batches"]) == 1
    batch = data["batches"][0]
    assert batch["retraction_batch_id"] == batch_id
    assert batch["kind"] == "manual"
    assert batch["reason"] == "裁判复核"
    assert len(batch["retractions"]) == 1
    assert batch["retractions"][0]["handover_id"] == 1
    assert batch["retractions"][0]["revision"] == 1
    assert batch["retractions"][0]["signed_at"]  # original signature time kept


def test_each_manual_retraction_is_a_separate_batch(client):
    put_sync(client, (1000, 1010, 5000))
    make_handover(client, 1470, 1480, 5470)
    publish(client, 1)
    first = retract(client, 1).json()["retraction_batch_id"]
    publish(client, 1)
    second = retract(client, 1).json()["retraction_batch_id"]

    assert second > first
    data = flow(client)
    assert [b["retraction_batch_id"] for b in data["batches"]] == [second, first]
    assert all(len(b["retractions"]) == 1 for b in data["batches"])


# ------------------------------------------------- same millisecond ordering


def test_batches_in_same_millisecond_keep_landing_order(client, monkeypatch):
    put_sync(client, (1000, 1010, 5000))
    make_handover(client, 1470, 1480, 5470)
    publish(client, 1)

    # Both withdrawals (and their batches) are stamped with the identical
    # wall-clock millisecond.  Ordering must still follow landing order, not
    # the (equal) timestamps.
    FrozenClock(monkeypatch, "2026-12-01T08:00:00.000+00:00").freeze()
    first = retract(client, 1).json()["retraction_batch_id"]
    publish(client, 1)
    second = retract(client, 1).json()["retraction_batch_id"]
    monkeypatch.undo()

    assert first != second and second > first
    data = flow(client)
    ids = [b["retraction_batch_id"] for b in data["batches"]]
    assert ids == sorted(ids, reverse=True) == [second, first]
    # The timestamps really are equal -- the id, not the clock, broke the tie.
    assert data["batches"][0]["created_at"] == data["batches"][1]["created_at"]


# ----------------------------------------------------------- clock roll-back


def test_clock_wound_backwards_still_orders_by_landing(client, monkeypatch):
    put_sync(client, (1000, 1010, 5000))
    make_handover(client, 1470, 1480, 5470)
    publish(client, 1)

    # First batch stamped "later" by the wall clock...
    clock = FrozenClock(monkeypatch, "2026-12-01T10:00:00.000+00:00")
    clock.freeze()
    earlier_batch = retract(client, 1).json()["retraction_batch_id"]
    publish(client, 1)

    # ...then the referee machine's clock is wound back before the next batch.
    clock.value = "2026-12-01T08:00:00.000+00:00"
    later_batch = retract(client, 1).json()["retraction_batch_id"]
    monkeypatch.undo()

    assert later_batch > earlier_batch
    data = flow(client)
    ids = [b["retraction_batch_id"] for b in data["batches"]]
    # Newer landing batch is first even though its timestamp is older.
    assert ids == [later_batch, earlier_batch]
    assert data["batches"][0]["created_at"] < data["batches"][1]["created_at"]


# --------------------------------------------- one correction, many withdrawals


def test_one_correction_batches_all_withdrawals_together(client):
    publish_two_active(client)
    r = put_sync(client, (1035, 1040, 5000), (2035, 2040, 6000))
    assert r.status_code == 200, r.text
    body = r.json()
    batch_id = body["retraction_batch_id"]
    assert batch_id is not None
    # Every withdrawn announcement points at the very same batch id.
    assert {p["retraction_batch_id"] for p in body["retracted_publications"]} == {
        batch_id
    }
    assert len(body["retracted_publications"]) == 2

    data = flow(client)
    assert len(data["batches"]) == 1
    batch = data["batches"][0]
    assert batch["kind"] == "correction"
    assert sorted(e["handover_id"] for e in batch["retractions"]) == [1, 2]
    for entry in batch["retractions"]:
        assert entry["retraction_batch_id"] == batch_id
        assert entry["close_reason"] == "sync_points_corrected_verdict_changed"
        assert entry["revision"] == 1
        assert entry["signed_at"]


def test_correction_without_withdrawal_emits_no_batch(client):
    publish_two_active(client)
    # A correction that keeps the same forced verdict withdraws nothing.
    r = put_sync(client, (1001, 1009, 5000), (2001, 2009, 6000))
    assert r.status_code == 200
    assert r.json()["retraction_batch_id"] is None
    assert r.json()["retracted_publications"] == []
    assert flow(client)["batches"] == []


def test_mixed_manual_and_correction_batches_order_descending(client):
    publish_two_active(client)

    # Manual withdrawal of handover 1 -> its own batch.
    manual_id = retract(client, 1, reason="人工复核").json()["retraction_batch_id"]

    # Correction withdraws handover 2 -> a separate correction batch, newer.
    correction_id = put_sync(
        client, (1035, 1040, 5000), (2035, 2040, 6000)
    ).json()["retraction_batch_id"]
    assert correction_id > manual_id

    data = flow(client)
    assert [b["retraction_batch_id"] for b in data["batches"]] == [
        correction_id,
        manual_id,
    ]
    kinds = {b["retraction_batch_id"]: b["kind"] for b in data["batches"]}
    assert kinds[manual_id] == "manual"
    assert kinds[correction_id] == "correction"


# ------------------------------------------------------- atomic write failure


def _install_update_failure(monkeypatch, db_path: str) -> None:
    """Make UPDATE publication statements fail on new connections.

    ``sqlite3.Connection`` is immutable in CPython, so replace
    ``Database.connect`` with a factory returning a connection subclass that
    raises on the publication status update.
    """

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.lstrip().upper().startswith("UPDATE PUBLICATION"):
                raise sqlite3.OperationalError("injected disk I/O error")
            return super().execute(sql, parameters)

    def factory_connect(self):
        conn = sqlite3.connect(
            self.path,
            timeout=10.0,
            isolation_level=None,  # explicit transactions only
            factory=FailingConnection,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    # Sanity: the helper is always used against the app's own database file.
    assert db_path
    monkeypatch.setattr(Database, "connect", factory_connect)


def test_failed_write_leaves_announcement_and_audit_untouched(
    client, monkeypatch, db_path
):
    put_sync(client, (1000, 1010, 5000))
    make_handover(client, 1470, 1480, 5470)
    publish(client, 1)
    before_flow = flow(client)
    assert before_flow["batches"] == []

    _install_update_failure(monkeypatch, db_path)
    with pytest.raises(sqlite3.OperationalError):
        retract(client, 1)
    monkeypatch.undo()  # restore before opening any further connection

    # The announcement is still active and the audit trail is still empty:
    # the batch row inserted earlier in the same transaction was rolled back.
    announcements = client.get("/api/public/announcements").json()["announcements"]
    assert [a["revision"] for a in announcements] == [1]
    assert flow(client) == before_flow


def test_failed_correction_creates_no_batch_and_keeps_announcements(
    client, monkeypatch, db_path
):
    publish_two_active(client)

    _install_update_failure(monkeypatch, db_path)
    with pytest.raises(sqlite3.OperationalError):
        put_sync(client, (1035, 1040, 5000), (2035, 2040, 6000))
    monkeypatch.undo()  # restore before opening any further connection

    # Sync points unchanged (rejected whole transaction) and nothing withdrawn.
    points = client.get("/api/sync-points").json()["sync_points"]
    assert [(p["a_from_ms"], p["b_ms"]) for p in points] == [
        (1000, 5000),
        (2000, 6000),
    ]
    announcements = client.get("/api/public/announcements").json()["announcements"]
    assert len(announcements) == 2
    assert flow(client)["batches"] == []


# ---------------------------------------------------- legacy database records


def _open_legacy_database(path: str) -> None:
    """Build a database in the *old* schema (no batch table / column)."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE race (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                name TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE sync_point (
                id INTEGER PRIMARY KEY AUTOINCREMENT, race_id INTEGER NOT NULL,
                position INTEGER NOT NULL, a_from_ms INTEGER NOT NULL,
                a_to_ms INTEGER NOT NULL, b_ms INTEGER NOT NULL
            );
            CREATE TABLE handover (
                id INTEGER PRIMARY KEY AUTOINCREMENT, race_id INTEGER NOT NULL,
                label TEXT NOT NULL DEFAULT '', zone_a_from_ms INTEGER NOT NULL,
                zone_a_to_ms INTEGER NOT NULL, handover_b_ms INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE publication (
                id INTEGER PRIMARY KEY AUTOINCREMENT, handover_id INTEGER NOT NULL,
                revision INTEGER NOT NULL, status TEXT NOT NULL,
                verdict TEXT NOT NULL, evidence_json TEXT NOT NULL,
                possible_from_ms INTEGER NOT NULL, possible_to_ms INTEGER NOT NULL,
                signed_at TEXT NOT NULL, closed_at TEXT, close_reason TEXT,
                UNIQUE (handover_id, revision)
            );
            INSERT INTO race VALUES (1, 'legacy', '2026-01-01T00:00:00.000+00:00');
            INSERT INTO handover (id, race_id, label, zone_a_from_ms, zone_a_to_ms,
                                  handover_b_ms, created_at)
                VALUES (1, 1, '旧交接', 1470, 1480, 5470,
                        '2026-01-01T00:00:01.000+00:00');
            INSERT INTO publication (handover_id, revision, status, verdict,
                                     evidence_json, possible_from_ms, possible_to_ms,
                                     signed_at, closed_at, close_reason)
                VALUES (1, 1, 'retracted', 'in_zone', '{}', 1470, 1480,
                        '2026-01-01T00:00:02.000+00:00',
                        '2026-01-01T00:00:03.000+00:00', 'referee_retracted');
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_legacy_retractions_remain_queryable_and_marked_unknown(db_path):
    _open_legacy_database(db_path)

    # Opening the app migrates the old database without touching its rows.
    app = create_app(db_path)
    with TestClient(app) as client:
        data = flow(client)
        assert data["batches"] == []
        assert len(data["legacy_retractions"]) == 1
        legacy = data["legacy_retractions"][0]
        assert legacy["handover_id"] == 1
        assert legacy["revision"] == 1
        assert legacy["close_reason"] == "referee_retracted"
        assert legacy["signed_at"] == "2026-01-01T00:00:02.000+00:00"
        assert legacy["retraction_batch_id"] is None  # unknown batch / ordering

        # A new withdrawal after migration gets a real batch and lands in the
        # normal flow, while the legacy entry stays separate and still queryable.
        put_sync(client, (1000, 1010, 5000))
        publish(client, 1)
        new_batch = retract(client, 1).json()["retraction_batch_id"]
        data = flow(client)
        assert [b["retraction_batch_id"] for b in data["batches"]] == [new_batch]
        assert len(data["legacy_retractions"]) == 1

        # Unknown / un-verifiable batch ids cannot be reconciled.
        assert client.get(
            "/api/publications/retractions/batches/999"
        ).status_code == 404


def test_migration_is_idempotent(db_path):
    _open_legacy_database(db_path)
    db = Database(db_path)
    db.init()
    db.init()  # second run must not error or duplicate anything
    conn = sqlite3.connect(db_path)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(publication)")]
        assert cols.count("retraction_batch_id") == 1
        n = conn.execute("SELECT COUNT(*) FROM retraction_batch").fetchone()[0]
        assert n == 0
    finally:
        conn.close()


# ------------------------------------------------- reconciliation & restart


def test_batch_id_reconciles_and_survives_restart(db_path):
    app = create_app(db_path)
    with TestClient(app) as client:
        put_sync(client, (1000, 1010, 5000))
        make_handover(client, 1470, 1480, 5470)
        publish(client, 1)
        batch_id = retract(client, 1, reason="对账测试").json()["retraction_batch_id"]

    # Simulate a process restart: a brand-new app over the same database file.
    app2 = create_app(db_path)
    with TestClient(app2) as client2:
        looked_up = client2.get(
            f"/api/publications/retractions/batches/{batch_id}"
        )
        assert looked_up.status_code == 200
        batch = looked_up.json()
        assert batch["retraction_batch_id"] == batch_id
        assert batch["kind"] == "manual"
        assert batch["reason"] == "对账测试"
        assert batch["retractions"][0]["revision"] == 1

        ids = [
            b["retraction_batch_id"]
            for b in flow(client2)["batches"]
        ]
        assert ids == [batch_id]


def test_batch_ids_are_monotonic_across_many_withdrawals(client):
    put_sync(client, (1000, 1010, 5000))
    make_handover(client, 1470, 1480, 5470)
    ids = []
    for _ in range(5):
        publish(client, 1)
        ids.append(retract(client, 1).json()["retraction_batch_id"])
    assert ids == sorted(ids)
    assert len(set(ids)) == 5  # never reused
    assert [b["retraction_batch_id"] for b in flow(client)["batches"]] == list(
        reversed(ids)
    )
