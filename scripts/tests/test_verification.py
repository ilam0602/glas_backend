"""Tests for migration_lib.verification -- Phase 3 (VERIFY), read-only."""

from migration_lib.planning import CreditEntry, MigrationPlan, NftRecord
from migration_lib.verification import (
    run_verification,
    verify_credit_total,
    verify_glas_price,
    verify_glas_solvency,
    verify_nft_spot_check,
    verify_nft_supply,
    verify_one_post_provenance,
    verify_post_provenance_spot_check,
)
from web3 import Web3

from tests.conftest import FakeContract, FakeFirestore

NFT_ADDRESS = "0x000000000000000000000000000000000000Cafe"
TARGET_NFT = "0x0000000000000000000000000000000000000004"
SOURCE_NFT = "0x0000000000000000000000000000000000000001"


def _plan_with_one_virtual_token(user_hash_hex: str) -> MigrationPlan:
    plan = MigrationPlan(
        source_nft="s-nft",
        source_token="s-token",
        source_glas="s-glas",
        target_nft="t-nft",
        target_token="t-token",
        target_glas="t-glas",
        source_chain_id=11155111,
    )
    plan.nft_records = [
        NftRecord(1, "virtual", user_hash_hex, None, "ipfs://one"),
    ]
    return plan


def test_verify_nft_supply_passes_when_counts_match():
    contract = FakeContract(handlers={"totalSupply": {"result": 496}})
    result = verify_nft_supply(contract, 496)
    assert result.passed is True


def test_verify_nft_supply_fails_when_counts_differ():
    contract = FakeContract(handlers={"totalSupply": {"result": 495}})
    result = verify_nft_supply(contract, 496)
    assert result.passed is False


def test_verify_nft_spot_check_passes_for_matching_virtual_token():
    contract = FakeContract(
        address=NFT_ADDRESS,
        handlers={
            "ownerOf": {"result": lambda token_id: NFT_ADDRESS},
            "tokenURI": {"result": lambda token_id: "ipfs://one"},
            "getVirtualOwner": {"result": lambda token_id: Web3.to_bytes(hexstr="aa")},
        },
    )
    record = NftRecord(1, "virtual", "aa", None, "ipfs://one")

    results = verify_nft_spot_check(contract, [record], sample_size=1)

    assert results[0].passed is True


def test_verify_nft_spot_check_fails_on_uri_mismatch():
    contract = FakeContract(
        address=NFT_ADDRESS,
        handlers={
            "ownerOf": {"result": lambda token_id: NFT_ADDRESS},
            "tokenURI": {"result": lambda token_id: "ipfs://WRONG"},
            "getVirtualOwner": {"result": lambda token_id: Web3.to_bytes(hexstr="aa")},
        },
    )
    record = NftRecord(1, "virtual", "aa", None, "ipfs://one")

    results = verify_nft_spot_check(contract, [record], sample_size=1)

    assert results[0].passed is False


def test_verify_nft_spot_check_passes_for_matching_address_token():
    recipient = "0x000000000000000000000000000000000000Cafe"
    contract = FakeContract(
        handlers={
            "ownerOf": {"result": lambda token_id: recipient},
            "tokenURI": {"result": lambda token_id: "ipfs://ext"},
        }
    )
    record = NftRecord(2, "address", None, recipient, "ipfs://ext")

    results = verify_nft_spot_check(contract, [record], sample_size=1)

    assert results[0].passed is True


def test_verify_credit_total_matches_plan():
    contract = FakeContract(handlers={"totalVirtualBalance": {"result": 1000}})
    result = verify_credit_total(contract, 1000, "token")
    assert result.passed is True


def test_verify_credit_total_mismatch_fails():
    contract = FakeContract(handlers={"totalVirtualBalance": {"result": 999}})
    result = verify_credit_total(contract, 1000, "glas")
    assert result.passed is False


def test_verify_glas_solvency_passes_when_pool_covers_virtual_balance():
    contract = FakeContract(
        handlers={"getPoolBalance": {"result": 1000}, "totalVirtualBalance": {"result": 900}}
    )
    assert verify_glas_solvency(contract).passed is True


def test_verify_glas_solvency_fails_when_pool_is_short():
    contract = FakeContract(
        handlers={"getPoolBalance": {"result": 500}, "totalVirtualBalance": {"result": 900}}
    )
    assert verify_glas_solvency(contract).passed is False


def test_verify_glas_price_matches():
    contract = FakeContract(handlers={"glasPriceUsd": {"result": 42}})
    assert verify_glas_price(contract, 42).passed is True


def test_run_verification_aggregates_all_checks():
    plan = _plan_with_one_virtual_token("aa")
    plan.token_entries = [CreditEntry("alice", "bb", 5)]
    plan.glas_entries = [CreditEntry("alice", "cc", 7)]
    plan.glas_v1_price_usd_wei = 42

    target_nft = FakeContract(
        address=NFT_ADDRESS,
        handlers={
            "totalSupply": {"result": 1},
            "ownerOf": {"result": lambda token_id: NFT_ADDRESS},
            "tokenURI": {"result": lambda token_id: "ipfs://one"},
            "getVirtualOwner": {"result": lambda token_id: Web3.to_bytes(hexstr="aa")},
        },
    )
    target_token = FakeContract(handlers={"totalVirtualBalance": {"result": 5}})
    target_glas = FakeContract(
        handlers={
            "totalVirtualBalance": {"result": 7},
            "getPoolBalance": {"result": 7},
            "glasPriceUsd": {"result": 42},
        }
    )

    results = run_verification(plan, target_nft, target_token, target_glas)

    assert all(r.passed for r in results)
    # supply + 1 spot-check + token total + glas total + solvency + price
    assert len(results) == 6


# ---------------------------------------------------------------------------
# posts/{tokenId} provenance spot-check.
# ---------------------------------------------------------------------------


def _plan_with_one_token_for_provenance() -> MigrationPlan:
    plan = MigrationPlan(
        source_nft=SOURCE_NFT,
        source_token="s-token",
        source_glas="s-glas",
        target_nft=TARGET_NFT,
        target_token="t-token",
        target_glas="t-glas",
        source_chain_id=11155111,
    )
    plan.nft_records = [NftRecord(1, "virtual", "aa", None, "ipfs://one")]
    return plan


def test_verify_one_post_provenance_passes_when_fields_match():
    db = FakeFirestore(
        collections={
            "posts": {
                "1": {
                    "contractAddress": TARGET_NFT,
                    "chainId": 1,
                    "legacy": True,
                    "legacyContract": SOURCE_NFT,
                    "legacyChainId": 11155111,
                }
            }
        }
    )
    record = NftRecord(1, "virtual", "aa", None, "ipfs://one")

    result = verify_one_post_provenance(db, record, TARGET_NFT, 1, SOURCE_NFT, 11155111)

    assert result.passed is True


def test_verify_one_post_provenance_fails_on_wrong_chain_id():
    db = FakeFirestore(
        collections={
            "posts": {
                "1": {
                    "contractAddress": TARGET_NFT,
                    "chainId": 999,  # wrong
                    "legacy": True,
                    "legacyContract": SOURCE_NFT,
                    "legacyChainId": 11155111,
                }
            }
        }
    )
    record = NftRecord(1, "virtual", "aa", None, "ipfs://one")

    result = verify_one_post_provenance(db, record, TARGET_NFT, 1, SOURCE_NFT, 11155111)

    assert result.passed is False


def test_verify_one_post_provenance_returns_none_when_no_post_doc():
    """Externally-held tokens may have no post doc at all -- that's not a
    verification failure, just an excluded sample."""
    db = FakeFirestore()
    record = NftRecord(1, "address", None, "0xsomeone", "ipfs://one")

    result = verify_one_post_provenance(db, record, TARGET_NFT, 1, SOURCE_NFT, 11155111)

    assert result is None


def test_verify_post_provenance_spot_check_excludes_missing_docs():
    db = FakeFirestore(
        collections={
            "posts": {
                "1": {
                    "contractAddress": TARGET_NFT,
                    "chainId": 1,
                    "legacy": True,
                    "legacyContract": SOURCE_NFT,
                    "legacyChainId": 11155111,
                }
                # tokenId 2 has no post doc at all.
            }
        }
    )
    records = [
        NftRecord(1, "virtual", "aa", None, "ipfs://one"),
        NftRecord(2, "address", None, "0xsomeone", "ipfs://two"),
    ]

    results = verify_post_provenance_spot_check(
        db, records, TARGET_NFT, 1, SOURCE_NFT, 11155111, sample_size=2
    )

    assert len(results) == 1
    assert results[0].passed is True


def test_run_verification_includes_post_provenance_when_firestore_db_given():
    plan = _plan_with_one_token_for_provenance()
    db = FakeFirestore(
        collections={
            "posts": {
                "1": {
                    "contractAddress": TARGET_NFT,
                    "chainId": 1,
                    "legacy": True,
                    "legacyContract": SOURCE_NFT,
                    "legacyChainId": 11155111,
                }
            }
        }
    )
    target_nft = FakeContract(
        address=TARGET_NFT,
        handlers={
            "totalSupply": {"result": 1},
            "ownerOf": {"result": lambda token_id: TARGET_NFT},
            "tokenURI": {"result": lambda token_id: "ipfs://one"},
            "getVirtualOwner": {"result": lambda token_id: Web3.to_bytes(hexstr="aa")},
        },
    )
    target_token = FakeContract(handlers={"totalVirtualBalance": {"result": 0}})
    target_glas = FakeContract(
        handlers={
            "totalVirtualBalance": {"result": 0},
            "getPoolBalance": {"result": 0},
            "glasPriceUsd": {"result": 0},
        }
    )

    results = run_verification(
        plan, target_nft, target_token, target_glas, firestore_db=db, target_chain_id=1
    )

    assert all(r.passed for r in results)
    assert any(r.name == "post_provenance_1" for r in results)


def test_run_verification_omits_post_provenance_when_firestore_db_is_none():
    plan = _plan_with_one_token_for_provenance()
    target_nft = FakeContract(
        address=TARGET_NFT,
        handlers={
            "totalSupply": {"result": 1},
            "ownerOf": {"result": lambda token_id: TARGET_NFT},
            "tokenURI": {"result": lambda token_id: "ipfs://one"},
            "getVirtualOwner": {"result": lambda token_id: Web3.to_bytes(hexstr="aa")},
        },
    )
    target_token = FakeContract(handlers={"totalVirtualBalance": {"result": 0}})
    target_glas = FakeContract(
        handlers={
            "totalVirtualBalance": {"result": 0},
            "getPoolBalance": {"result": 0},
            "glasPriceUsd": {"result": 0},
        }
    )

    results = run_verification(plan, target_nft, target_token, target_glas)

    assert not any(r.name.startswith("post_provenance_") for r in results)
