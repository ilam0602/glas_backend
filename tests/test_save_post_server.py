"""Tests for `save_post_server`'s NEW provenance fields (contractAddress /
chainId) -- see the shared posts/{tokenId} schema the mobile client reads for
the Legacy badge + explorer links. Only migration_lib (not save_post_server)
is allowed to write legacy / legacyContract / legacyChainId."""

from web3 import Web3

import fakes_common
import server


def _setup(monkeypatch):
    firestore_db = fakes_common.FakeFirestoreDb()
    monkeypatch.setattr(server, "firestore_db", firestore_db)
    # _user_email() falls back to firebase_auth.get_user(user_id) when there's
    # no users/{uid} doc (not seeded here) -- stub it so this unit test never
    # touches the real Firebase Admin client.
    monkeypatch.setattr(
        server.firebase_auth, "get_user", lambda uid: type("U", (), {"email": ""})()
    )
    return firestore_db


def _saved_post(firestore_db, token_id):
    return firestore_db.collection("posts").document(str(token_id)).get().to_dict()


def test_new_post_gets_checksummed_contract_address_and_chain_id(monkeypatch):
    firestore_db = _setup(monkeypatch)

    server.save_post_server(
        token_id=101,
        response_data={
            "ipfs_uri": "ipfs://abc",
            "transaction_hash": "0xhash",
            "mediaType": "photo",
        },
        user_id="u1",
        is_private=False,
        caption=None,
        circle_slug=None,
    )

    post = _saved_post(firestore_db, 101)
    assert post["contractAddress"] == server.POST_CONTRACT_ADDRESS
    assert post["contractAddress"] == Web3.to_checksum_address(server.CONTRACT_ADDRESS)
    assert post["chainId"] == server.POST_CHAIN_ID
    assert isinstance(post["chainId"], int)


def test_new_post_never_writes_legacy_fields(monkeypatch):
    """New posts are never migrated posts -- legacy/legacyContract/
    legacyChainId are migration_lib's responsibility, not save_post_server's."""
    firestore_db = _setup(monkeypatch)

    server.save_post_server(
        token_id=102,
        response_data={"ipfs_uri": "ipfs://abc", "mediaType": "photo"},
        user_id="u1",
        is_private=False,
        caption=None,
        circle_slug=None,
    )

    post = _saved_post(firestore_db, 102)
    assert "legacy" not in post
    assert "legacyContract" not in post
    assert "legacyChainId" not in post


def test_chain_id_is_read_once_at_startup_not_per_save(monkeypatch):
    """POST_CHAIN_ID must be a module-level constant computed at import time,
    not re-fetched from the chain on every save_post_server call. Pin this by
    making w3.eth.chain_id explode if it's ever accessed during the call."""
    firestore_db = _setup(monkeypatch)

    def _boom():
        raise AssertionError("chain_id must not be queried per-request")

    monkeypatch.setattr(
        type(server.w3.eth), "chain_id", property(lambda self: _boom()), raising=False
    )

    server.save_post_server(
        token_id=103,
        response_data={"ipfs_uri": "ipfs://abc", "mediaType": "photo"},
        user_id="u1",
        is_private=False,
        caption=None,
        circle_slug=None,
    )

    post = _saved_post(firestore_db, 103)
    assert post["chainId"] == server.POST_CHAIN_ID
