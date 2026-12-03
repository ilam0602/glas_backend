"""Tests for migration_lib.execution -- Phase 2 (EXECUTE) safety behavior.

Every test here uses FakeContract/FakeWeb3/FakeAccount from
tests/conftest.py -- never a live RPC call of any kind, per this project's
hard safety requirement.
"""

import pytest
from migration_lib.checkpoint import (
    Checkpoint,
    fingerprint_credit_batch,
    fingerprint_nft_batch,
)
from migration_lib.execution import (
    MigrationSafetyError,
    TransactionSender,
    ensure_glas_setup,
    ensure_legacy_source_set,
    ensure_migration_closed,
    preverify_credit_batch_untouched,
    resolve_pending_batch,
    run_credit_batches,
    run_nft_batches,
)
from migration_lib.planning import CreditEntry, NftRecord

from tests.conftest import FakeAccount, FakeContract, FakeEth, FakeFirestore, FakeWeb3

TARGET_NFT = "0x0000000000000000000000000000000000000004"
SOURCE_NFT = "0x0000000000000000000000000000000000000001"

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


def _sender(fake_eth=None):
    fake_w3 = FakeWeb3(fake_eth or FakeEth())
    account = FakeAccount()
    return TransactionSender(fake_w3, account, fake_w3.eth.chain_id), fake_w3


# ---------------------------------------------------------------------------
# Dry-run invariant: nothing is ever sent without going through send().
# ---------------------------------------------------------------------------


def test_preverify_does_not_touch_the_signer_or_send_anything():
    """The pre-verify check is read-only -- it must never build/sign/send
    a transaction itself, regardless of outcome."""
    contract = FakeContract(handlers={"getVirtualBalance": {"result": lambda h: 0}})
    entries = [CreditEntry("alice", "aa", 1)]

    preverify_credit_batch_untouched(contract, entries)

    assert contract.send_log == []


# ---------------------------------------------------------------------------
# Pre-verify refusal path (nonzero sampled balance halts the batch).
# ---------------------------------------------------------------------------


def test_preverify_passes_when_all_sampled_balances_are_zero():
    contract = FakeContract(handlers={"getVirtualBalance": {"result": lambda h: 0}})
    entries = [CreditEntry("alice", "aa", 1), CreditEntry("bob", "bb", 2)]

    preverify_credit_batch_untouched(contract, entries)  # must not raise


def test_preverify_refuses_when_a_sampled_user_already_has_balance():
    balances = {"aa": 0, "bb": 500}
    contract = FakeContract(handlers={"getVirtualBalance": {"result": lambda h: balances[h.hex()]}})
    entries = [CreditEntry("alice", "aa", 1), CreditEntry("bob", "bb", 2)]

    with pytest.raises(MigrationSafetyError, match="already has a"):
        preverify_credit_batch_untouched(contract, entries)


def test_run_credit_batches_halts_before_sending_when_preverify_fails():
    """The critical end-to-end safety path: a batch whose sampled user
    already has nonzero V2 balance must be refused BEFORE anything is
    sent, and the checkpoint must record nothing for it."""
    balances = {"aa": 777}  # already credited somehow
    contract = FakeContract(
        handlers={
            "getVirtualBalance": {"result": lambda h: balances.get(h.hex(), 0)},
            "migrateBatchCredit": {"result": None, "gas": 100_000},
        }
    )
    sender, _ = _sender()
    checkpoint = Checkpoint(path=None, data=Checkpoint._empty())
    checkpoint.save = lambda: None  # no disk I/O needed for this test

    batch = [CreditEntry("alice", "aa", 100)]

    with pytest.raises(MigrationSafetyError):
        run_credit_batches(contract, [batch], "token", sender, checkpoint)

    assert contract.send_log == []
    assert checkpoint.batch_status("token", fingerprint_credit_batch(batch)) is None


# ---------------------------------------------------------------------------
# Checkpoint skip/resume behavior.
# ---------------------------------------------------------------------------


def test_run_credit_batches_skips_a_batch_already_marked_done(tmp_path):
    contract = FakeContract(
        handlers={
            "getVirtualBalance": {"result": lambda h: 0},
            "migrateBatchCredit": {"result": None, "gas": 100_000},
        }
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    batch = [CreditEntry("alice", "aa", 100)]
    checkpoint.mark_batch_done("token", fingerprint_credit_batch(batch), "0xpriortx")

    run_credit_batches(contract, [batch], "token", sender, checkpoint)

    # Already done -> must not re-send, and must not even run the
    # pre-verify check (which would otherwise read on-chain state again).
    assert contract.send_log == []


def test_run_nft_batches_skips_a_batch_already_marked_done(tmp_path):
    contract = FakeContract(
        handlers={"migrateMintToVirtualBatch": {"result": None, "gas": 1_000_000}}
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    records = [NftRecord(1, "virtual", "aa", None, "ipfs://1")]
    checkpoint.mark_batch_done("nft", fingerprint_nft_batch([1]), "0xpriortx")

    run_nft_batches(contract, [records], "virtual", sender, checkpoint)

    assert contract.send_log == []


def test_run_nft_batches_sends_a_new_batch_and_checkpoints_it(tmp_path):
    contract = FakeContract(
        handlers={"migrateMintToVirtualBatch": {"result": None, "gas": 1_000_000}}
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    records = [NftRecord(1, "virtual", "aa", None, "ipfs://1")]

    run_nft_batches(contract, [records], "virtual", sender, checkpoint)

    assert len(contract.send_log) == 1
    assert contract.send_log[0][0] == "migrateMintToVirtualBatch"
    assert checkpoint.is_batch_done("nft", fingerprint_nft_batch([1]))


def test_run_nft_batches_address_kind_calls_address_batch_function(tmp_path):
    contract = FakeContract(
        handlers={"migrateMintToAddressBatch": {"result": None, "gas": 1_000_000}}
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    recipient = "0x000000000000000000000000000000000000Cafe"
    records = [NftRecord(9, "address", None, recipient, "ipfs://nine")]

    run_nft_batches(contract, [records], "address", sender, checkpoint)

    assert contract.send_log[0][0] == "migrateMintToAddressBatch"


# ---------------------------------------------------------------------------
# posts/{tokenId} provenance stamping (migration_lib.post_provenance).
# ---------------------------------------------------------------------------


def _provenance_kwargs(firestore_db):
    return {
        "firestore_db": firestore_db,
        "target_contract_address": TARGET_NFT,
        "target_chain_id": 1,
        "source_contract_address": SOURCE_NFT,
        "source_chain_id": 11155111,
    }


def test_run_nft_batches_stamps_provenance_on_confirmed_batch(tmp_path):
    contract = FakeContract(
        handlers={"migrateMintToVirtualBatch": {"result": None, "gas": 1_000_000}}
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    db = FakeFirestore(collections={"posts": {"1": {"userId": "u1"}}})
    records = [NftRecord(1, "virtual", "aa", None, "ipfs://1")]

    skipped = run_nft_batches(
        contract, [records], "virtual", sender, checkpoint, **_provenance_kwargs(db)
    )

    assert skipped == 0
    post = db.collection("posts").document("1").get().to_dict()
    assert post["contractAddress"] == TARGET_NFT
    assert post["chainId"] == 1
    assert post["legacy"] is True
    assert post["legacyContract"] == SOURCE_NFT
    assert post["legacyChainId"] == 11155111
    assert checkpoint.is_posts_stamped(
        "nft", fingerprint_nft_batch([1])
    )


def test_run_nft_batches_skips_missing_post_doc_and_counts_it(tmp_path):
    contract = FakeContract(
        handlers={"migrateMintToVirtualBatch": {"result": None, "gas": 1_000_000}}
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    db = FakeFirestore()  # no posts/1 doc at all
    records = [NftRecord(1, "virtual", "aa", None, "ipfs://1")]

    skipped = run_nft_batches(
        contract, [records], "virtual", sender, checkpoint, **_provenance_kwargs(db)
    )

    assert skipped == 1
    assert db.collection("posts").document("1").get().exists is False


def test_run_nft_batches_does_not_restamp_an_already_stamped_batch(tmp_path):
    """Resume safety: a batch already marked posts_stamped must not be
    re-written (harmless but wasteful per the task brief)."""
    contract = FakeContract(
        handlers={"migrateMintToVirtualBatch": {"result": None, "gas": 1_000_000}}
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    records = [NftRecord(1, "virtual", "aa", None, "ipfs://1")]
    fp = fingerprint_nft_batch([1])
    checkpoint.mark_batch_done("nft", fp, "0xpriortx")
    checkpoint.mark_posts_stamped("nft", fp, skipped_count=0)

    class _ExplodingFirestore:
        def collection(self, name):
            raise AssertionError("must not touch Firestore for an already-stamped batch")

    skipped = run_nft_batches(
        contract,
        [records],
        "virtual",
        sender,
        checkpoint,
        **_provenance_kwargs(_ExplodingFirestore()),
    )

    assert skipped == 0  # never recomputed; batch was already-done+stamped


def test_run_nft_batches_without_firestore_db_skips_stamping_entirely(tmp_path):
    """Default behavior (firestore_db=None) -- e.g. existing callers that
    haven't opted in -- must not touch Firestore at all."""
    contract = FakeContract(
        handlers={"migrateMintToVirtualBatch": {"result": None, "gas": 1_000_000}}
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    records = [NftRecord(1, "virtual", "aa", None, "ipfs://1")]

    skipped = run_nft_batches(contract, [records], "virtual", sender, checkpoint)

    assert skipped == 0
    assert not checkpoint.is_posts_stamped("nft", fingerprint_nft_batch([1]))


# ---------------------------------------------------------------------------
# resolve_pending_batch -- never auto-resend/auto-cancel.
# ---------------------------------------------------------------------------


def test_resolve_pending_batch_succeeds_silently_when_receipt_is_confirmed():
    fake_eth = FakeEth()
    fake_eth.receipts["0xpending1"] = {"status": 1, "blockNumber": 5}
    resolve_pending_batch(FakeWeb3(fake_eth), "0xpending1")  # must not raise


def test_resolve_pending_batch_halts_when_receipt_reverted():
    fake_eth = FakeEth()
    fake_eth.receipts["0xpending2"] = {"status": 0, "blockNumber": 6}
    with pytest.raises(MigrationSafetyError, match="reverted"):
        resolve_pending_batch(FakeWeb3(fake_eth), "0xpending2")


def test_resolve_pending_batch_halts_when_receipt_not_found():
    fake_eth = FakeEth()
    with pytest.raises(MigrationSafetyError, match="no receipt was found"):
        resolve_pending_batch(FakeWeb3(fake_eth), "0xneverminedtx")


def test_run_credit_batches_resumes_pending_batch_via_resolve(tmp_path):
    """A batch left 'pending' by a prior crashed run must be resolved by
    reading its on-chain receipt, not re-sent."""
    contract = FakeContract(
        handlers={
            "getVirtualBalance": {"result": lambda h: 0},
            "migrateBatchCredit": {"result": None, "gas": 100_000},
        }
    )
    fake_eth = FakeEth()
    sender, _ = _sender(fake_eth)
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    batch = [CreditEntry("alice", "aa", 100)]
    fp = fingerprint_credit_batch(batch)
    checkpoint.mark_batch_pending("token", fp, "0xpriortx-confirmed")
    fake_eth.receipts["0xpriortx-confirmed"] = {"status": 1, "blockNumber": 1}

    run_credit_batches(contract, [batch], "token", sender, checkpoint)

    assert contract.send_log == []  # never re-sent
    assert checkpoint.is_batch_done("token", fp)


# ---------------------------------------------------------------------------
# setLegacySource / closeMigration: getter-driven, never catch-a-revert.
# ---------------------------------------------------------------------------


def test_ensure_legacy_source_set_skips_when_nft_getter_shows_already_set(tmp_path):
    contract = FakeContract(
        handlers={"legacyContract": {"result": "0x00000000000000000000000000000000000009aA"}}
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")

    ensure_legacy_source_set(contract, "nft", "0xsource", 11155111, sender, checkpoint)

    assert contract.send_log == []
    assert checkpoint.data["legacy_source_set"]["nft"] is True


def test_ensure_legacy_source_set_sends_when_nft_getter_shows_unset(tmp_path):
    contract = FakeContract(
        handlers={
            "legacyContract": {"result": ZERO_ADDRESS},
            "setLegacySource": {"result": None, "gas": 50_000},
        }
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")

    ensure_legacy_source_set(
        contract, "nft", "0x00000000000000000000000000000000000001aB", 11155111, sender, checkpoint
    )

    assert contract.send_log[0][0] == "setLegacySource"
    assert checkpoint.data["legacy_source_set"]["nft"] is True


def test_ensure_legacy_source_set_skips_for_token_when_already_set(tmp_path):
    contract = FakeContract(handlers={"legacySourceSet": {"result": True}})
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")

    ensure_legacy_source_set(contract, "token", "0xsource", 11155111, sender, checkpoint)

    assert contract.send_log == []


def test_ensure_migration_closed_skips_when_already_closed(tmp_path):
    contract = FakeContract(handlers={"migrationOpen": {"result": False}})
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")

    ensure_migration_closed(contract, "token", sender, checkpoint)

    assert contract.send_log == []
    assert checkpoint.data["close_migration"]["token"] is True


def test_ensure_migration_closed_sends_when_still_open(tmp_path):
    contract = FakeContract(
        handlers={
            "migrationOpen": {"result": True},
            "closeMigration": {"result": None, "gas": 50_000},
        }
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")

    ensure_migration_closed(contract, "nft", sender, checkpoint)

    assert contract.send_log[0][0] == "closeMigration"


# ---------------------------------------------------------------------------
# Glas setup (setPrice + mintToPool).
# ---------------------------------------------------------------------------


def test_ensure_glas_setup_sets_price_and_mints_pool_once(tmp_path):
    contract = FakeContract(
        handlers={
            "setPrice": {"result": None, "gas": 50_000},
            "mintToPool": {"result": None, "gas": 50_000},
        }
    )
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")

    ensure_glas_setup(contract, 500_000_000_000_000_000, 1_000, sender, checkpoint)

    names = [name for name, _args in contract.send_log]
    assert names == ["setPrice", "mintToPool"]
    assert checkpoint.data["glas_setup"]["price_set"] is True
    assert checkpoint.data["glas_setup"]["pool_minted_total_wei"] == 1_000


def test_ensure_glas_setup_tops_up_remaining_amount_only(tmp_path):
    contract = FakeContract(handlers={"mintToPool": {"result": None, "gas": 50_000}})
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    checkpoint.mark_glas_price_set()
    checkpoint.mark_glas_pool_minted(400)

    ensure_glas_setup(contract, 1, 1_000, sender, checkpoint)

    assert contract.send_log == [("mintToPool", (600,))]
    assert checkpoint.data["glas_setup"]["pool_minted_total_wei"] == 1_000


def test_ensure_glas_setup_noop_when_fully_done(tmp_path):
    contract = FakeContract()  # no handlers -- any call would raise
    sender, _ = _sender()
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    checkpoint.mark_glas_price_set()
    checkpoint.mark_glas_pool_minted(1_000)

    ensure_glas_setup(contract, 1, 1_000, sender, checkpoint)  # must not raise


# ---------------------------------------------------------------------------
# TransactionSender itself: revert handling.
# ---------------------------------------------------------------------------


def test_transaction_sender_wait_raises_on_revert():
    fake_eth = FakeEth()
    fake_eth.default_receipt_status = 0
    sender, _ = _sender(fake_eth)
    contract = FakeContract(handlers={"mintToPool": {"result": None, "gas": 50_000}})

    tx_hash = sender.send(contract.functions.mintToPool(1), 50_000)
    with pytest.raises(MigrationSafetyError, match="reverted"):
        sender.wait(tx_hash)
