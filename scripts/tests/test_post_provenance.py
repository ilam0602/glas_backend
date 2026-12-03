"""Tests for migration_lib.post_provenance -- the migration driver's one
deliberate write path (posts/{tokenId} provenance stamping)."""

from migration_lib.post_provenance import stamp_batch_provenance

from tests.conftest import FakeFirestore

TARGET_NFT = "0x0000000000000000000000000000000000000004"
SOURCE_NFT = "0x0000000000000000000000000000000000000001"


def test_stamps_exact_schema_fields_on_existing_post_doc():
    db = FakeFirestore(collections={"posts": {"1": {"caption": "hi", "userId": "u1"}}})

    skipped = stamp_batch_provenance(
        db,
        token_ids=[1],
        target_contract_address=TARGET_NFT,
        target_chain_id=1,
        source_contract_address=SOURCE_NFT,
        source_chain_id=11155111,
    )

    assert skipped == 0
    doc = db.collection("posts").document("1").get().to_dict()
    # Pre-existing fields are untouched (merge-set, never clobbered).
    assert doc["caption"] == "hi"
    assert doc["userId"] == "u1"
    # Exact field names per the shared posts/{tokenId} schema.
    assert doc["contractAddress"] == TARGET_NFT
    assert doc["chainId"] == 1
    assert doc["legacy"] is True
    assert doc["legacyContract"] == SOURCE_NFT
    assert doc["legacyChainId"] == 11155111


def test_addresses_are_checksummed():
    lower_target = TARGET_NFT.lower()
    lower_source = SOURCE_NFT.lower()
    db = FakeFirestore(collections={"posts": {"1": {}}})

    stamp_batch_provenance(
        db,
        token_ids=[1],
        target_contract_address=lower_target,
        target_chain_id=1,
        source_contract_address=lower_source,
        source_chain_id=11155111,
    )

    doc = db.collection("posts").document("1").get().to_dict()
    assert doc["contractAddress"] == TARGET_NFT
    assert doc["legacyContract"] == SOURCE_NFT


def test_skips_tokens_with_no_post_doc_and_counts_them():
    # Only tokenId "2" has a post doc; "1" and "3" don't (e.g. externally-
    # held V1 tokens never saved as an app post).
    db = FakeFirestore(collections={"posts": {"2": {"userId": "u1"}}})

    skipped = stamp_batch_provenance(
        db,
        token_ids=[1, 2, 3],
        target_contract_address=TARGET_NFT,
        target_chain_id=1,
        source_contract_address=SOURCE_NFT,
        source_chain_id=11155111,
    )

    assert skipped == 2
    assert db.collection("posts").document("1").get().exists is False
    assert db.collection("posts").document("3").get().exists is False
    assert db.collection("posts").document("2").get().to_dict()["contractAddress"] == TARGET_NFT


def test_never_writes_legacy_false_or_touches_unrelated_fields():
    """Sanity check against the schema's hard rule: legacy is only ever
    written True by this module, never False -- and unrelated posts (not in
    this batch) are left completely alone."""
    db = FakeFirestore(
        collections={
            "posts": {
                "1": {"userId": "u1"},
                "999": {"userId": "untouched", "legacy": True},
            }
        }
    )

    stamp_batch_provenance(
        db,
        token_ids=[1],
        target_contract_address=TARGET_NFT,
        target_chain_id=1,
        source_contract_address=SOURCE_NFT,
        source_chain_id=11155111,
    )

    untouched = db.collection("posts").document("999").get().to_dict()
    assert untouched == {"userId": "untouched", "legacy": True}
