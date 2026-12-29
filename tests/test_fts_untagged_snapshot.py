"""One untagged-row scan per full check; idle passes use point lookups.

The per-channel untagged probe scans the whole FTS5 table (``channel_id`` is
UNINDEXED) once per channel. The pass now takes that predicate from a single
materialized snapshot. Detection, repair, rollback and next-pass recovery must not
change; an unavailable snapshot falls back to the fresh per-channel checks.
"""
import sqlite3
from types import SimpleNamespace

from src.discord.channel_logger import ChannelLogger
from src.search.fts import FullTextIndex

PER_CHANNEL_UNTAGGED = "FROM channel_log_fts AS f WHERE f.channel_id="
BATCHED_UNTAGGED = "SELECT DISTINCT f.channel_id FROM channel_log_fts"


def msg(identity, channel, content=None):
    return SimpleNamespace(
        id=identity, content=f"message {identity}" if content is None else content,
        channel=SimpleNamespace(id=channel, guild=SimpleNamespace(id=9)),
        created_at=SimpleNamespace(timestamp=lambda: 100.0))


def build(tmp_path, channels=(1, 2, 3, 4, 5, 6), per_channel=3):
    logger = ChannelLogger(tmp_path / "logs")
    index = FullTextIndex(str(tmp_path / "fts.db"))
    for channel in channels:
        for n in range(per_channel):
            logger.log_message(msg(channel * 100 + n, channel))
    assert logger.index_to_fts(index) == len(channels) * per_channel
    return logger, index


def rowids(index, channel):
    return [r[0] for r in index._conn.execute(
        "SELECT rowid FROM channel_log_fts WHERE channel_id=? ORDER BY rowid", (str(channel),))]


def untagged_row(index, channel, text="untagged marker"):
    index._conn.execute(
        "INSERT INTO channel_log_fts(content, author, channel_id, timestamp) "
        "VALUES (?, 'Unknown', ?, '1.0')", (text, str(channel)))
    index._conn.commit()


def consistent(index, channels):
    return {str(c): not index.channel_needs_reconciliation(str(c)) for c in channels}


def check_pass(logger, index, *, indexed, full):
    statements = []
    index._conn.set_trace_callback(statements.append)
    try:
        assert logger.index_to_fts(index) == indexed
    finally:
        index._conn.set_trace_callback(None)
    assert sum(BATCHED_UNTAGGED in sql for sql in statements) == int(full)
    if not full:
        assert not any(PER_CHANNEL_UNTAGGED in sql for sql in statements)


def test_snapshot_matches_the_fresh_predicate_in_every_state(tmp_path):
    logger, index = build(tmp_path)
    logger.log_message(msg(901, 7, content=""))  # an empty-content-only channel
    logger.index_to_fts(index)
    untagged_row(index, 2)
    first_of_1 = rowids(index, 1)[0]
    index._conn.execute("INSERT INTO channel_log_identity VALUES ('3', 'wrong', ?)", (first_of_1,))
    index._conn.execute("INSERT INTO channel_log_identity VALUES ('4', 'gone', 999999)")
    index._conn.execute("DELETE FROM channel_log_cursor WHERE channel_id='5'")
    untagged_row(index, "07")  # source-less, and not the same ID as channel 7
    index._conn.commit()
    snapshot = index.untagged_channel_snapshot()
    assert snapshot == frozenset({"2", "07"})
    for channel in ("1", "2", "3", "4", "5", "6", "7"):
        assert index.channel_needs_reconciliation_cached(channel, snapshot) is \
            index.channel_needs_reconciliation(channel), channel
    assert [c for c in "1234567" if index.channel_needs_reconciliation(c)] == ["2", "3", "4", "5"]


def test_first_pass_runs_one_untagged_scan_then_skips_it(tmp_path):
    _, index = build(tmp_path)
    logger = ChannelLogger(tmp_path / "logs")
    statements = []
    index._conn.set_trace_callback(statements.append)
    assert logger.index_to_fts(index) == 0
    index._conn.set_trace_callback(None)
    assert sum(BATCHED_UNTAGGED in s for s in statements) == 1
    assert not [s for s in statements if PER_CHANNEL_UNTAGGED in s]
    statements.clear()
    index._conn.set_trace_callback(statements.append)
    assert logger.index_to_fts(index) == 0
    index._conn.set_trace_callback(None)
    assert not [s for s in statements if "NOT EXISTS" in s]


def test_one_pass_repairs_several_channels_including_a_later_dangling_mapping(tmp_path):
    logger, index = build(tmp_path, channels=(1, 2))
    untagged_row(index, 1)
    victim = rowids(index, 1)[0]  # channel 1's repair deletes this row
    index._conn.execute("INSERT INTO channel_log_identity VALUES ('2', 'wrong', ?)", (victim,))
    index._conn.commit()
    assert index.untagged_channel_snapshot() == frozenset({"1"})  # channel 2 relies on fresh checks
    assert logger.index_to_fts(index) == 6
    assert consistent(index, (1, 2)) == {"1": True, "2": True}
    assert len(rowids(index, 1)) == 3 and len(rowids(index, 2)) == 3


def test_flagged_but_healthy_channel_is_not_rebuilt(tmp_path, monkeypatch):
    _, index = build(tmp_path, channels=(1,))
    logger = ChannelLogger(tmp_path / "logs")
    before = rowids(index, 1)
    monkeypatch.setattr(index, "untagged_channel_snapshot", lambda: frozenset({"1"}))
    assert logger.index_to_fts(index) == 0  # the in-lock recheck acknowledges "empty"
    assert rowids(index, 1) == before


def test_failed_repair_keeps_every_table_and_the_next_pass_repairs(tmp_path, monkeypatch):
    logger, index = build(tmp_path, channels=(1, 2))
    untagged_row(index, 1)

    def tables():
        return [index._conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()
                for t in ("channel_log_fts", "channel_log_identity", "channel_log_cursor")]

    before = tables()

    def broken(self, path, deadline):
        yield [{"message_id": "100", "content": "partial", "channel_id": "1"}]
        raise RuntimeError("fixture source failure")

    monkeypatch.setattr(ChannelLogger, "_initial_index_batches", broken)
    logger.index_to_fts(index)
    assert tables() == before
    monkeypatch.undo()
    assert logger.index_to_fts(index) == 3
    assert consistent(index, (1, 2)) == {"1": True, "2": True}


def test_fault_after_a_healthy_pass_is_repaired_on_the_next_pass(tmp_path):
    logger, index = build(tmp_path, channels=(1, 2))
    assert logger.index_to_fts(index) == 0
    untagged_row(index, 2)
    assert logger.index_to_fts(index) == 3  # a fresh snapshot, nothing reused across calls
    assert consistent(index, (1, 2)) == {"1": True, "2": True}


def test_unavailable_snapshot_uses_fresh_checks_and_keeps_progress_rules(tmp_path, monkeypatch):
    _, index = build(tmp_path, channels=(1, 2))
    logger = ChannelLogger(tmp_path / "logs")
    monkeypatch.setattr(index, "untagged_channel_snapshot", lambda: None)
    fresh = index.channel_needs_reconciliation
    calls = []

    def checked(channel_id):
        calls.append(channel_id)
        if channel_id == "2":
            raise sqlite3.OperationalError("fixture check failure")
        return fresh(channel_id)

    monkeypatch.setattr(index, "channel_needs_reconciliation", checked)
    cursor_2 = index.channel_cursor("2")
    logger.log_message(msg(150, 1))
    logger.log_message(msg(250, 2))
    assert logger.index_to_fts(index) == 1  # channel 1 advances, channel 2 does not
    assert sorted(calls) == ["1", "2"]
    assert index.channel_cursor("2") == cursor_2
    monkeypatch.undo()
    assert logger.index_to_fts(index) == 1  # channel 2's message is indexed once it can be checked


def test_snapshot_query_failure_is_unavailable_not_healthy(tmp_path):
    logger, index = build(tmp_path, channels=(1, 2))
    untagged_row(index, 1)
    real = index._conn

    class FailingSnapshot:
        def __getattr__(self, name):
            return getattr(real, name)

        def execute(self, sql, *args):
            if BATCHED_UNTAGGED in sql:
                raise sqlite3.OperationalError("fixture snapshot failure")
            return real.execute(sql, *args)

    index._conn = FailingSnapshot()
    try:
        assert index.untagged_channel_snapshot() is None
        assert logger.index_to_fts(index) == 3  # the fresh per-channel check still finds the fault
    finally:
        index._conn = real
    assert consistent(index, (1, 2)) == {"1": True, "2": True}


def test_untagged_row_written_mid_pass_waits_for_the_next_pass(tmp_path, monkeypatch):
    """Boundary: production has one channel-row writer (this indexer). A row inserted by
    an unsupported writer after the snapshot is found by the next pass, not this one."""
    _, index = build(tmp_path, channels=(1, 2))
    logger = ChannelLogger(tmp_path / "logs")
    taken = index.untagged_channel_snapshot

    def snapshot_then_foreign_write():
        result = taken()
        with sqlite3.connect(tmp_path / "fts.db") as other:
            other.execute("INSERT INTO channel_log_fts(channel_id, content) VALUES ('2', 'x')")
        return result

    monkeypatch.setattr(index, "untagged_channel_snapshot", snapshot_then_foreign_write)
    assert logger.index_to_fts(index) == 0
    assert index.channel_needs_reconciliation("2")
    monkeypatch.undo()
    assert logger.index_to_fts(index) == 3
    assert consistent(index, (1, 2)) == {"1": True, "2": True}


def test_rows_of_channels_without_a_log_are_left_alone(tmp_path):
    logger, index = build(tmp_path, channels=(1,))
    index.index_channel_messages([{"channel_id": "99", "message_id": "x", "content": "other"}])
    untagged_row(index, 99)
    before = rowids(index, 99)
    assert "99" in index.untagged_channel_snapshot()
    assert logger.index_to_fts(index) == 0
    assert rowids(index, 99) == before


def test_raising_snapshot_falls_back_and_a_failed_repair_keeps_every_table(tmp_path, monkeypatch):
    logger, index = build(tmp_path, channels=(1, 2))
    untagged_row(index, 1)

    def tables():
        return [index._conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()
                for t in ("channel_log_fts", "channel_log_identity", "channel_log_cursor")]

    def unavailable():
        raise RuntimeError("fixture snapshot failure")

    def broken(self, path, deadline):
        yield [{"message_id": "100", "content": "partial", "channel_id": "1"}]
        raise RuntimeError("fixture source failure")

    before = tables()
    monkeypatch.setattr(index, "untagged_channel_snapshot", unavailable)
    monkeypatch.setattr(ChannelLogger, "_initial_index_batches", broken)
    logger.index_to_fts(index)  # the fresh fallback check found channel 1; the repair failed
    assert tables() == before
    monkeypatch.undo()
    assert logger.index_to_fts(index) == 3
    assert consistent(index, (1, 2)) == {"1": True, "2": True}


def test_a_closed_index_has_no_snapshot_and_refuses_the_cached_check(tmp_path):
    import pytest

    from src.search.errors import SearchExecutionError

    _logger, index = build(tmp_path, channels=(1,))
    index._conn.close()
    assert index.channel_check_version() is None
    index._conn = None
    assert index.channel_check_version() is None
    assert index.untagged_channel_snapshot() is None
    with pytest.raises(SearchExecutionError):
        index.channel_needs_reconciliation_cached("1", frozenset())


def test_unavailable_version_forces_this_and_the_next_full_check(tmp_path):
    logger, index = build(tmp_path, channels=(1,))
    check_pass(logger, index, indexed=0, full=False)

    def deny_version(action, name, value, database, source):
        if action == sqlite3.SQLITE_PRAGMA and name == "data_version":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    index._conn.set_authorizer(deny_version)
    try:
        assert index.channel_check_version() is None
        check_pass(logger, index, indexed=0, full=True)
    finally:
        index._conn.set_authorizer(None)
    check_pass(logger, index, indexed=0, full=True)
    check_pass(logger, index, indexed=0, full=False)


def test_failed_clear_rolls_back_and_forces_a_full_check(tmp_path):
    logger, index = build(tmp_path, channels=(1, 2))
    conn = index._conn

    def tables():
        return [conn.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid").fetchall()
                for table in ("channel_log_fts", "channel_log_identity", "channel_log_cursor")]

    conn.execute("CREATE TEMP TRIGGER fail_clear BEFORE DELETE ON channel_log_identity "
                 "BEGIN SELECT RAISE(ABORT, 'failed after FTS delete'); END")
    check_pass(logger, index, indexed=0, full=False)
    before = tables()
    assert index.clear_channel_logs() is False
    assert not conn.in_transaction
    assert tables() == before
    check_pass(logger, index, indexed=0, full=True)


def test_damaged_channel_with_empty_log_retries_until_records_return(tmp_path):
    logger, index = build(tmp_path, channels=(1, 2))
    path = tmp_path / "logs" / "1.jsonl"
    records = path.read_bytes()
    path.write_bytes(b"")
    untagged_row(index, 1)
    before = rowids(index, 1)
    for identity in (250, 251):
        logger.log_message(msg(identity, 2))
        check_pass(logger, index, indexed=1, full=True)
        assert rowids(index, 1) == before
        assert consistent(index, (1, 2)) == {"1": False, "2": True}
    assert len(rowids(index, 2)) == 5

    path.write_bytes(records)
    check_pass(logger, index, indexed=3, full=True)
    assert len(rowids(index, 1)) == 3
    assert consistent(index, (1, 2)) == {"1": True, "2": True}
    check_pass(logger, index, indexed=0, full=False)


def test_restart_finds_stale_index(tmp_path):
    logger, index = build(tmp_path, channels=(1,))
    untagged_row(index, 1)
    index._conn.close()
    index = FullTextIndex(str(tmp_path / "fts.db"))
    assert logger.index_to_fts(index) == 3
    assert not index.channel_needs_reconciliation("1")


def test_external_commit_finds_dangling_identity_and_indexes_append(tmp_path):
    logger, index = build(tmp_path, channels=(1, 2))
    with sqlite3.connect(tmp_path / "fts.db") as other:
        other.execute("DELETE FROM channel_log_fts WHERE rowid=?", (rowids(index, 1)[0],))
    logger.log_message(msg(250, 2))
    assert logger.index_to_fts(index) == 4
    assert consistent(index, (1, 2)) == {"1": True, "2": True}


def test_failed_local_write_rechecks_even_without_sqlite_changes(tmp_path):
    logger, index = build(tmp_path, channels=(1,))
    # Simulate silent damage within a trusted write. Neither data_version nor
    # untracked changes can detect it; the subsequent failure must invalidate.
    index._conn.execute("CREATE TEMP TRIGGER damage AFTER INSERT ON channel_log_cursor "
                        "BEGIN INSERT INTO channel_log_identity VALUES ('1','gone',99999); END")
    logger.log_message(msg(150, 1))
    assert logger.index_to_fts(index) == 1
    index._conn.execute("DROP TRIGGER damage")
    assert index.channel_needs_reconciliation("1")
    version = index.channel_check_version()
    index._conn.execute("CREATE TEMP TRIGGER fail BEFORE INSERT ON channel_log_cursor "
                        "BEGIN SELECT RAISE(ABORT, 'failure'); END")
    assert index.index_channel_batch([], channel_id="1", cursor_identity="x").status == "error"
    index._conn.execute("DROP TRIGGER fail")
    assert index.channel_check_version() != version
    assert logger.index_to_fts(index) == 4
    assert not index.channel_needs_reconciliation("1")


def test_idle_sqlite_steps_with_empty_log(tmp_path):
    def steps(size):
        root = tmp_path / str(size)
        logger, index = build(root, channels=(1,), per_channel=size)
        assert logger.index_to_fts(index) == 0
        assert index.index_session("s", "text", "1", 1)
        assert index.index_knowledge_chunk("k", "text", "source", 0)
        calls = []
        sql = []
        index._conn.set_trace_callback(sql.append)
        index._conn.set_progress_handler(lambda: calls.append(1) or 0, 1)
        assert logger.index_to_fts(index) == 0
        index._conn.set_progress_handler(None, 0)
        # Reconciliation installs its own deadline handler, so use SQL trace
        # for the empty file case rather than silently counting a partial pass.
        (root / "logs" / "empty.jsonl").touch()
        assert logger.index_to_fts(index) == 0
        sql.clear()
        assert logger.index_to_fts(index) == 0
        assert not any("NOT EXISTS" in statement for statement in sql)
        return len(calls)

    assert 0 < steps(2000) <= steps(10) + 10
