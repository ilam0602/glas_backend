"""Tests for migration_lib.planning -- Phase 1 (PLAN) building."""

from migration_lib.hashing import compute_user_id_hash, platform_wallet_hash
from migration_lib.planning import (
    MigrationPlan,
    build_glas_entries,
    build_token_entries,
    chunk_list,
    enumerate_v1_nfts,
    plan_from_dict,
    plan_to_dict,
)
from web3 import Web3

from tests.conftest import FakeContract, FakeFirestore

SOURCE_NFT_ADDRESS = "0x00000000000000000000000000000000000001aB"


def _nft_contract(token_owners: dict, image_links: dict, virtual_owners: dict) -> FakeContract:
    """Builds a FakeContract shaped like the V1 AuthenSnap ERC721Enumerable
    surface this script reads from.

    Args:
        token_owners: tokenId -> owner address (checksum or not).
        image_links: tokenId -> tokenURI string.
        virtual_owners: tokenId -> userIdHash bytes, for tokens in custody.
    """
    token_ids = sorted(token_owners.keys())

    return FakeContract(
        address=SOURCE_NFT_ADDRESS,
        handlers={
            "totalSupply": {"result": len(token_ids)},
            "tokenByIndex": {"result": lambda i: token_ids[i]},
            "ownerOf": {"result": lambda token_id: token_owners[token_id]},
            "tokenURI": {"result": lambda token_id: image_links[token_id]},
            "getVirtualOwner": {"result": lambda token_id: virtual_owners.get(token_id, b"\x00" * 32)},
        },
    )


def test_enumerate_v1_nfts_all_virtual():
    custody = Web3.to_checksum_address(SOURCE_NFT_ADDRESS)
    user_hash = compute_user_id_hash("alice")
    contract = _nft_contract(
        token_owners={1: custody, 2: custody},
        image_links={1: "ipfs://one", 2: "ipfs://two"},
        virtual_owners={1: user_hash, 2: user_hash},
    )

    records = enumerate_v1_nfts(contract, SOURCE_NFT_ADDRESS)

    assert len(records) == 2
    assert all(r.kind == "virtual" for r in records)
    assert records[0].token_id == 1
    assert records[0].user_id_hash == user_hash.hex()
    assert records[0].recipient is None
    assert records[1].image_link == "ipfs://two"


def test_enumerate_v1_nfts_all_external():
    custody = Web3.to_checksum_address(SOURCE_NFT_ADDRESS)
    real_wallet = "0x000000000000000000000000000000000000Cafe"
    contract = _nft_contract(
        token_owners={5: Web3.to_checksum_address(real_wallet)},
        image_links={5: "ipfs://five"},
        virtual_owners={},
    )

    records = enumerate_v1_nfts(contract, SOURCE_NFT_ADDRESS)

    assert len(records) == 1
    assert records[0].kind == "address"
    assert records[0].recipient == Web3.to_checksum_address(real_wallet)
    assert records[0].user_id_hash is None
    assert custody != records[0].recipient


def test_enumerate_v1_nfts_mixed_ownership():
    custody = Web3.to_checksum_address(SOURCE_NFT_ADDRESS)
    real_wallet = Web3.to_checksum_address("0x000000000000000000000000000000000000Cafe")
    user_hash = compute_user_id_hash("bob")
    contract = _nft_contract(
        token_owners={1: custody, 2: real_wallet, 3: custody},
        image_links={1: "ipfs://a", 2: "ipfs://b", 3: "ipfs://c"},
        virtual_owners={1: user_hash, 3: user_hash},
    )

    records = enumerate_v1_nfts(contract, SOURCE_NFT_ADDRESS)

    kinds = {r.token_id: r.kind for r in records}
    assert kinds == {1: "virtual", 2: "address", 3: "virtual"}


def test_build_token_entries_firestore_mode_reads_earned_balance():
    firestore_db = FakeFirestore(
        {
            "tokenBalances": {
                "alice": {"earnedBalance": 5, "purchasedBalance": 999},
                "bob": {"earnedBalance": 0},
            }
        }
    )
    source_token = FakeContract(handlers={"getPlatformBalance": {"result": 0}})

    entries = build_token_entries(["alice", "bob"], firestore_db, source_token, "firestore")

    assert len(entries) == 1  # bob has 0 earned -> excluded
    assert entries[0].user_id == "alice"
    assert entries[0].amount_wei == Web3.to_wei(5, "ether")
    assert entries[0].user_id_hash == compute_user_id_hash("alice").hex()


def test_build_token_entries_chain_mode_reads_v1_onchain_balance():
    firestore_db = FakeFirestore({"tokenBalances": {"alice": {"earnedBalance": 999}}})
    onchain_balances = {compute_user_id_hash("alice"): Web3.to_wei(7, "ether")}
    source_token = FakeContract(
        handlers={
            "getVirtualBalance": {"result": lambda h: onchain_balances.get(h, 0)},
            "getPlatformBalance": {"result": 0},
        }
    )

    entries = build_token_entries(["alice"], firestore_db, source_token, "chain")

    # Chain mode ignores the (stale/untrusted) Firestore value entirely.
    assert entries[0].amount_wei == Web3.to_wei(7, "ether")


def test_build_token_entries_includes_platform_bucket():
    firestore_db = FakeFirestore({"tokenBalances": {}})
    source_token = FakeContract(handlers={"getPlatformBalance": {"result": Web3.to_wei(3, "ether")}})

    entries = build_token_entries([], firestore_db, source_token, "firestore")

    assert len(entries) == 1
    assert entries[0].user_id == "__PLATFORM__"
    assert entries[0].user_id_hash == platform_wallet_hash().hex()
    assert entries[0].amount_wei == Web3.to_wei(3, "ether")


def test_build_glas_entries_always_reads_onchain_never_firestore():
    # GLAS has no Firestore mirror at all -- build_glas_entries takes no
    # firestore_db argument by design (see planning.py's module docstring).
    onchain_balances = {
        compute_user_id_hash("alice"): Web3.to_wei(2, "ether"),
        compute_user_id_hash("bob"): 0,
    }
    source_glas = FakeContract(
        handlers={"getVirtualBalance": {"result": lambda h: onchain_balances.get(h, 0)}}
    )

    entries = build_glas_entries(["alice", "bob"], source_glas)

    assert len(entries) == 1  # bob is zero -> excluded
    assert entries[0].user_id == "alice"
    assert entries[0].amount_wei == Web3.to_wei(2, "ether")


def test_chunk_list_41_items_batches_of_40_plus_1():
    items = list(range(41))
    batches = chunk_list(items, 40)
    assert len(batches) == 2
    assert len(batches[0]) == 40
    assert len(batches[1]) == 1
    assert batches[0] + batches[1] == items


def test_chunk_list_501_items_batches_of_500_plus_1():
    items = list(range(501))
    batches = chunk_list(items, 500)
    assert len(batches) == 2
    assert len(batches[0]) == 500
    assert len(batches[1]) == 1


def test_chunk_list_exact_multiple_has_no_trailing_partial_batch():
    items = list(range(80))
    batches = chunk_list(items, 40)
    assert len(batches) == 2
    assert all(len(b) == 40 for b in batches)


def test_chunk_list_empty_returns_no_batches():
    assert chunk_list([], 40) == []


def test_plan_round_trip_through_json_dict():
    plan = MigrationPlan(
        source_nft="0xsourceNft",
        source_token="0xsourceToken",
        source_glas="0xsourceGlas",
        target_nft="0xtargetNft",
        target_token="0xtargetToken",
        target_glas="0xtargetGlas",
        source_chain_id=11155111,
    )
    plan.glas_v1_price_usd_wei = Web3.to_wei("0.5", "ether")
    plan.glas_v1_pool_balance_wei = Web3.to_wei(100, "ether")

    restored = plan_from_dict(plan_to_dict(plan))

    assert restored.source_chain_id == plan.source_chain_id
    assert restored.glas_v1_price_usd_wei == plan.glas_v1_price_usd_wei
    assert restored.nft_records == plan.nft_records == []
    assert restored.token_total_wei == 0
    assert restored.glas_total_wei == 0
