"""Request-local routing with disposable credentials and no upstream calls."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from src.llm import codex_auth as ca
from src.llm.account_key import opaque_account_key
from tests.test_codex_account_mutation_regressions import creds
from tests.test_codex_refresh_chain_reload import SingleUseOAuth


def make_pool(tmp_path, rows):
    path = tmp_path / "canonical.json"
    path.write_text(json.dumps(rows))
    return path, ca.CodexAuthPool(str(path))


def exhaust(pool, index):
    pool.quota.record_headers(pool._quota_key(index), {
        "x-codex-primary-used-percent": "100",
        "x-codex-primary-window-minutes": "300",
        "x-codex-primary-reset-after-seconds": "3600",
    })


async def test_exclude_duplicate_logins_wrap_from_manual_and_preserve_selection(tmp_path):
    duplicate = {**creds("other-login"), "account_id": "A"}
    _, pool = make_pool(tmp_path, [creds("B"), creds("C"), creds("A"), duplicate])
    await pool.set_active(2)
    _, _, first = await pool.acquire()
    key, label = pool.request_account(first)
    assert (key, label) == (opaque_account_key("A"), "account 3")
    assert pool.request_account(3) == (key, "account 4")
    excluded = {key}
    token, account_id, second = await pool.acquire_ready_for_request(excluded, preferred=key)
    assert (token, account_id, second) == ("synthetic-B", "B", 0)
    assert excluded == {key}
    excluded.add(pool.request_account(second)[0])
    assert await pool.acquire_ready_for_request(excluded) == ("synthetic-C", "C", 1)
    assert await pool.acquire_ready_for_request(excluded | {pool.request_account(1)[0]}) is None
    assert (pool._current_index, pool._manual_active_index) == (2, 2)
    assert all(not auth.is_rate_limited() for auth in pool._accounts)
    assert await pool.acquire() == ("synthetic-A", "A", 2)


async def test_ready_only_no_probe_on_exhaustion_or_token_failure(tmp_path, monkeypatch):
    _, pool = make_pool(tmp_path, [creds(a) for a in "ABCDE"])
    await pool.set_active(0)
    exhaust(pool, 0)
    pool._accounts[1].mark_rate_limited(3600)
    monkeypatch.setattr(pool._accounts[2], "is_configured", lambda: False)
    failures = AsyncMock(side_effect=OSError("unreadable"))
    monkeypatch.setattr(pool._accounts[3], "get_access_token", failures)
    preferred, _ = pool.request_account(0)
    assert await pool.acquire_ready_for_request(set(), preferred) == ("synthetic-A", "A", 0)
    assert await pool.acquire_ready_for_request(set()) == ("synthetic-E", "E", 4)
    failures.assert_awaited_once()
    pool._accounts[4].mark_rate_limited(3600)
    assert await pool.acquire_ready_for_request(set()) is None
    assert failures.await_count == 2
    assert not pool._accounts[3].is_rate_limited()
    assert (pool._current_index, pool._manual_active_index) == (0, 0)


async def test_preference_and_original_label_survive_wait_and_pool_replacement(tmp_path):
    original = {**creds("A"), "email": "private@example.invalid", "label": "  Work  "}
    path, pool = make_pool(tmp_path, [original, creds("B")])
    _, _, lease = await pool.acquire()
    key, label = pool.request_account(lease)
    assert (key, label) == (opaque_account_key("A"), "Work")
    path.write_text(json.dumps([creds("B"), {**original, "label": "Renamed"}]))
    await pool.reload_async()
    await pool.set_active(0)
    assert pool.request_account(lease) == (key, "Work")
    assert pool.request_account(int(lease)) == (opaque_account_key("B"), "account 1")
    assert pool.request_account(1) == (key, "Renamed")
    assert await pool.acquire_ready_for_request(set(), key) == ("synthetic-A", "A", 1)
    assert (pool._current_index, pool._manual_active_index) == (0, 0)
    path.write_text(json.dumps([creds("B")]))
    pool.reload()
    assert pool.request_account(lease) == (key, "Work")
    assert await pool.acquire_ready_for_request(set(), key) == ("synthetic-B", "B", 0)
    path.write_text("[]")
    pool.reload()
    assert await pool.acquire_ready_for_request(set(), key) is None
    replacement = ca.CodexAuthPool(str(path))
    assert replacement.request_account(lease) == (key, "Work")


async def test_legacy_login_has_nonempty_key_independent_of_bearer_and_slot(tmp_path):
    row = creds("legacy")
    del row["account_id"]
    path, pool = make_pool(tmp_path, row)
    _, _, lease = await pool.acquire()
    key, label = pool.request_account(lease)
    assert key and key not in row.values() and label == "account 1"
    pool.current._save({**row, "access_token": "synthetic-renewed"})
    pool.reload()
    assert await pool.acquire_ready_for_request({key}) is None
    assert await pool.acquire_ready_for_request(set(), key) == ("synthetic-renewed", "", 0)
    path.write_text(json.dumps({**row, "access_token": "synthetic-different"}))
    pool.reload()
    assert pool.request_account(0)[0] != key
    assert await pool.acquire_ready_for_request({key}) == ("synthetic-different", "", 0)


async def test_same_identity_reauthorized_during_wait_keeps_key_not_lease(tmp_path):
    path, pool = make_pool(tmp_path, [creds("A"), creds("B")])
    _, _, lease = await pool.acquire()
    key, _ = pool.request_account(lease)
    renewed = ca.mark_authorized_account({**creds("A"), "access_token": "synthetic-new"})
    path.write_text(json.dumps([creds("B"), renewed]))
    await pool.reload_async()
    assert await pool.acquire_ready_for_request({key}) == ("synthetic-B", "B", 0)
    result = await pool.acquire_ready_for_request(set(), preferred=key)
    assert result == ("synthetic-new", "A", 1)
    assert pool.request_account(result[2])[0] == key
    await pool.mark_limited(lease)
    assert all(not auth.is_rate_limited() for auth in pool._accounts)


async def test_parallel_reroutes_share_refresh_and_pin_reordered_owner(tmp_path, monkeypatch):
    expired = {**creds("B"), "expires_at": 0}
    path, pool = make_pool(tmp_path, [creds("A"), expired])
    key, _ = pool.request_account(0)
    transport = SingleUseOAuth()
    monkeypatch.setattr(ca.aiohttp, "ClientSession", transport.session)
    requests = [asyncio.create_task(pool.acquire_ready_for_request({key})) for _ in range(2)]
    try:
        await asyncio.wait_for(transport.entered.wait(), 5)
        assert not pool._pool_lock.locked()
        path.write_text(json.dumps([expired, creds("A")]))
        await pool.reload_async()
        await pool.set_active(1)
    finally:
        transport.release.set()
        results = await asyncio.wait_for(asyncio.gather(*requests), 5)
    assert results == [("synthetic-successor", "B", 0)] * 2
    assert transport.consumed == [expired["refresh_token"]]
    assert (pool._current_index, pool._manual_active_index) == (1, 1)
    rows = json.loads(path.read_text())
    path.write_text(json.dumps(rows[::-1]))
    pool.reload()
    await pool.mark_limited(results[0][2])
    assert pool._accounts[1].is_rate_limited()
    assert not pool.current.is_rate_limited()


@pytest.mark.parametrize("race", ["removed", "replaced", "duplicate", "bench", "quota"])
async def test_revalidate_after_token_await_and_rescan_live_pool(tmp_path, monkeypatch, race):
    path, pool = make_pool(tmp_path, [creds(a) for a in "ABC"])
    excluded = {pool.request_account(0)[0]}
    candidate = pool._accounts[1]

    async def token_during_change():
        if race in {"removed", "replaced"}:
            rows = [creds("A")] if race == "removed" else [creds("A"), creds("D")]
            path.write_text(json.dumps(rows))
            await pool.reload_async()
        elif race == "duplicate":
            candidate._save(creds("A"))  # Refreshed JWT now identifies the excluded account.
        elif race == "bench":
            await pool.mark_auth_failed(1)
        else:
            exhaust(pool, 1)
        return "synthetic-stale"

    monkeypatch.setattr(candidate, "get_access_token", token_during_change)
    result = await pool.acquire_ready_for_request(excluded)
    if race == "removed":
        assert result is None
    elif race == "replaced":
        assert result == ("synthetic-D", "D", 1)
    else:
        assert result == ("synthetic-C", "C", 2)
    assert pool._current_index == 0


async def test_cancelled_token_lookup_never_tries_next_login(tmp_path, monkeypatch):
    _, pool = make_pool(tmp_path, [creds("A"), creds("B")])
    await pool.set_active(0)
    cancelled = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(pool.current, "get_access_token", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await pool.acquire_ready_for_request(set())
    assert (pool._current_index, pool._manual_active_index) == (0, 0)
    assert not pool.current.is_rate_limited()
