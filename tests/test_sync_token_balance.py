"""Route-level tests for POST /sync-token-balance (server.sync_token_balance).

GAS_ABUSE_AUDIT-2026-11-25 finding #2: this route used to mint an arbitrary
CLIENT-SUPPLIED `additionalAmount` on-chain with no ledger validation and no
rate limit. These tests pin the fix: the server recomputes the mintable
delta itself (earnedBalance - live on-chain balance) and ignores whatever
`additionalAmount` the client sends, plus a 5/day cap.
"""
from types import SimpleNamespace

import server
from fakes_common import (
    FakeContract,
    FakeFirestoreDb,
    auth_headers,
    fake_send_contract_transaction,
    fake_transactional,
    install_auth,
)

USER_ID = "user-1"


def _post(client, body, headers=None):
    return client.post("/sync-token-balance", json=body, headers=headers)


def _install(monkeypatch, *, earned=1000, purchased=0, on_chain_balance=0):
    db = FakeFirestoreDb()
    db.collection("tokenBalances").seed(
        USER_ID, {"purchasedBalance": purchased, "earnedBalance": earned}
    )
    monkeypatch.setattr(server, "firestore_db", db)
    monkeypatch.setattr(
        server, "fb_firestore", SimpleNamespace(transactional=fake_transactional)
    )
    monkeypatch.setattr(
        server,
        "token_contract",
        FakeContract(getVirtualBalance=server.w3.to_wei(on_chain_balance, "ether")),
    )
    send_fn = fake_send_contract_transaction()
    monkeypatch.setattr(server, "send_contract_transaction", send_fn)
    return db, send_fn


def test_token_contract_not_configured_is_500(monkeypatch):
    monkeypatch.setattr(server, "token_contract", None)
    client = server.app.test_client()
    resp = _post(client, {"userId": USER_ID})
    assert resp.status_code == 500


def test_missing_user_id_is_400(monkeypatch):
    monkeypatch.setattr(server, "token_contract", FakeContract())
    client = server.app.test_client()
    resp = _post(client, {"additionalAmount": 999999})
    assert resp.status_code == 400


def test_no_token_is_401(monkeypatch):
    monkeypatch.setattr(server, "token_contract", FakeContract())
    client = server.app.test_client()
    resp = _post(client, {"userId": USER_ID})
    assert resp.status_code == 401


def test_mismatched_uid_is_403(monkeypatch):
    monkeypatch.setattr(server, "token_contract", FakeContract())
    install_auth(monkeypatch, server, "someone-else")
    client = server.app.test_client()
    resp = _post(client, {"userId": USER_ID}, headers=auth_headers())
    assert resp.status_code == 403


def test_client_supplied_amount_is_ignored_server_computes_delta(monkeypatch):
    """The whole point of the fix: whatever `additionalAmount` the client
    sends is irrelevant. The server mints earnedBalance(1000) -
    on-chain(200) = 800, not the client's absurd 999999999."""
    install_auth(monkeypatch, server, USER_ID)
    db, send_fn = _install(monkeypatch, earned=1000, on_chain_balance=200)
    client = server.app.test_client()

    resp = _post(
        client,
        {"userId": USER_ID, "additionalAmount": 999999999},
        headers=auth_headers(),
    )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["syncedAmount"] == 800

    # Exactly one mint, for the SERVER-computed delta (in wei), never the
    # client's number.
    assert len(send_fn.calls) == 1
    _fn_call, _gas_limit, essential = send_fn.calls[0]
    assert essential is False

    mint_calls = [c for c in server.token_contract.functions.calls if c[0] == "mintToVirtual"]
    assert len(mint_calls) == 1
    _name, args, _kwargs = mint_calls[0]
    assert args == (server.compute_user_id_hash(USER_ID), server.w3.to_wei(800, "ether"))

    # Bookkeeping updated to the new on-chain total.
    assert db.collection("tokenBalances").document(USER_ID).get().to_dict()["lastOnChainBalance"] == 1000


def test_already_synced_is_a_noop_success(monkeypatch):
    """on-chain balance already >= earned -> no mint, still 200."""
    install_auth(monkeypatch, server, USER_ID)
    _install(monkeypatch, earned=500, on_chain_balance=500)
    client = server.app.test_client()

    resp = _post(client, {"userId": USER_ID}, headers=auth_headers())

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["syncedAmount"] == 0


def test_sixth_call_same_day_is_429(monkeypatch):
    """RATE_LIMIT_SYNC_BALANCE_PER_DAY=5: a 6th call the same UTC day is
    rejected before any chain call."""
    import rate_limiting

    install_auth(monkeypatch, server, USER_ID)
    _db, send_fn = _install(monkeypatch, earned=1000, on_chain_balance=0)
    client = server.app.test_client()

    for _ in range(rate_limiting.RATE_LIMIT_SYNC_BALANCE_PER_DAY):
        resp = _post(client, {"userId": USER_ID}, headers=auth_headers())
        assert resp.status_code == 200

    resp = _post(client, {"userId": USER_ID}, headers=auth_headers())
    assert resp.status_code == 429
    body = resp.get_json()
    assert "retryAfter" in body
    # Only the first N calls minted (the (N+1)th was rejected before chain).
    assert len(send_fn.calls) == rate_limiting.RATE_LIMIT_SYNC_BALANCE_PER_DAY


def test_concurrent_syncs_do_not_double_mint(monkeypatch):
    """Code-review fix (TOCTOU): two near-simultaneous syncs must not both
    read the same stale on-chain balance and each mint the full delta.
    sync_balance_lock serializes read->delta->mint, so the second request
    observes the first one's mint and mints nothing.

    The fake chain updates its virtual balance inside the (slow) fake send,
    so WITHOUT the lock both threads would read 0 and mint 1000 each; WITH
    the lock total minted is exactly 1000.
    """
    import threading
    import time

    from fakes_common import FakeFirestoreDb as RealFakeDb
    from fakes_common import FakeTxHash

    install_auth(monkeypatch, server, USER_ID)

    db = RealFakeDb()
    db.collection("tokenBalances").seed(
        USER_ID, {"purchasedBalance": 0, "earnedBalance": 1000}
    )
    monkeypatch.setattr(server, "firestore_db", db)
    monkeypatch.setattr(
        server, "fb_firestore", SimpleNamespace(transactional=fake_transactional)
    )

    chain = {"on_chain_wei": 0}

    class DynFunctions:
        def getVirtualBalance(self, *_a, **_kw):
            return SimpleNamespace(call=lambda: chain["on_chain_wei"])

        def mintToVirtual(self, _user_hash, amount_wei):
            return SimpleNamespace(amount_wei=amount_wei)

    monkeypatch.setattr(
        server, "token_contract", SimpleNamespace(functions=DynFunctions())
    )

    minted = []

    def slow_send(fn_call, _gas_limit, essential=False):
        time.sleep(0.05)  # widen the race window
        minted.append(fn_call.amount_wei)
        chain["on_chain_wei"] += fn_call.amount_wei
        return FakeTxHash(), {}

    monkeypatch.setattr(server, "send_contract_transaction", slow_send)

    results = []

    def _hit():
        client = server.app.test_client()
        resp = _post(client, {"userId": USER_ID}, headers=auth_headers())
        results.append(resp.status_code)

    threads = [threading.Thread(target=_hit) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == [200, 200]
    # Exactly ONE mint of the full 1000-token delta; the second request saw
    # the updated chain balance and minted nothing.
    assert minted == [server.w3.to_wei(1000, "ether")]
