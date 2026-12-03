"""Route-level tests for POST /remint-post (server.remint_post).

GAS_ABUSE_AUDIT-2026-11-25 finding #5: this route used to mint a brand new
token for ANY tokenId with no existence/ownership check at all. These tests
pin the fix: the post must exist and be owned by the caller.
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
TOKEN_ID = 100


def _post(client, body, headers=None):
    return client.post("/remint-post", json=body, headers=headers)


def _install_rate_limit_fakes(monkeypatch, db):
    monkeypatch.setattr(server, "firestore_db", db)
    monkeypatch.setattr(
        server, "fb_firestore", SimpleNamespace(transactional=fake_transactional)
    )


def _install_chain(monkeypatch, *, new_token_id=200):
    monkeypatch.setattr(server, "contract", FakeContract())
    send_fn = fake_send_contract_transaction()
    monkeypatch.setattr(server, "send_contract_transaction", send_fn)
    monkeypatch.setattr(
        server, "extract_virtual_mint_token_id", lambda receipt, contract: new_token_id
    )
    monkeypatch.setattr(
        server, "pin_metadata_to_ipfs", lambda *args, **kwargs: "ipfs://new-metadata"
    )
    return send_fn


def test_missing_fields_returns_400():
    client = server.app.test_client()
    resp = _post(client, {"userId": USER_ID})
    assert resp.status_code == 400


def test_no_token_is_401():
    client = server.app.test_client()
    resp = _post(client, {"userId": USER_ID, "tokenId": TOKEN_ID, "ipfsUrl": "ipfs://x"})
    assert resp.status_code == 401


def test_mismatched_uid_is_403(monkeypatch):
    install_auth(monkeypatch, server, "someone-else")
    client = server.app.test_client()
    resp = _post(
        client,
        {"userId": USER_ID, "tokenId": TOKEN_ID, "ipfsUrl": "ipfs://x"},
        headers=auth_headers(),
    )
    assert resp.status_code == 403


def test_firebase_not_configured_is_500(monkeypatch):
    install_auth(monkeypatch, server, USER_ID)
    monkeypatch.setattr(server, "firestore_db", None)
    client = server.app.test_client()
    resp = _post(
        client,
        {"userId": USER_ID, "tokenId": TOKEN_ID, "ipfsUrl": "ipfs://x"},
        headers=auth_headers(),
    )
    assert resp.status_code == 500


def test_nonexistent_post_is_404(monkeypatch):
    install_auth(monkeypatch, server, USER_ID)
    db = FakeFirestoreDb()
    _install_rate_limit_fakes(monkeypatch, db)
    _install_chain(monkeypatch)
    client = server.app.test_client()

    resp = _post(
        client,
        {"userId": USER_ID, "tokenId": TOKEN_ID, "ipfsUrl": "ipfs://x"},
        headers=auth_headers(),
    )

    assert resp.status_code == 404


def test_wrong_owner_is_403_and_never_mints(monkeypatch):
    """The core fix: a post owned by someone else must be rejected before
    any metadata pin or on-chain mint happens."""
    install_auth(monkeypatch, server, USER_ID)
    db = FakeFirestoreDb()
    db.collection("posts").seed(
        str(TOKEN_ID), {"userId": "someone-else", "tokenId": TOKEN_ID}
    )
    _install_rate_limit_fakes(monkeypatch, db)
    send_fn = _install_chain(monkeypatch)
    client = server.app.test_client()

    resp = _post(
        client,
        {"userId": USER_ID, "tokenId": TOKEN_ID, "ipfsUrl": "ipfs://x"},
        headers=auth_headers(),
    )

    assert resp.status_code == 403
    assert len(send_fn.calls) == 0


def test_owner_can_remint(monkeypatch):
    install_auth(monkeypatch, server, USER_ID)
    db = FakeFirestoreDb()
    db.collection("posts").seed(
        str(TOKEN_ID), {"userId": USER_ID, "tokenId": TOKEN_ID}
    )
    _install_rate_limit_fakes(monkeypatch, db)
    send_fn = _install_chain(monkeypatch, new_token_id=321)
    client = server.app.test_client()

    resp = _post(
        client,
        {"userId": USER_ID, "tokenId": TOKEN_ID, "ipfsUrl": "ipfs://original"},
        headers=auth_headers(),
    )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["token_id"] == 321
    assert len(send_fn.calls) == 1


def test_eleventh_mint_counter_call_same_day_is_429(monkeypatch):
    """/remint-post shares the combined 40/day mint counter -- lower the cap
    via monkeypatch so the test doesn't need 41 iterations."""
    import rate_limiting

    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINTS_PER_DAY", 1)
    install_auth(monkeypatch, server, USER_ID)
    db = FakeFirestoreDb()
    db.collection("posts").seed(
        str(TOKEN_ID), {"userId": USER_ID, "tokenId": TOKEN_ID}
    )
    _install_rate_limit_fakes(monkeypatch, db)
    send_fn = _install_chain(monkeypatch)
    client = server.app.test_client()

    resp = _post(
        client,
        {"userId": USER_ID, "tokenId": TOKEN_ID, "ipfsUrl": "ipfs://original"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200

    resp = _post(
        client,
        {"userId": USER_ID, "tokenId": TOKEN_ID, "ipfsUrl": "ipfs://original"},
        headers=auth_headers(),
    )
    assert resp.status_code == 429
    assert len(send_fn.calls) == 1
