"""Tests for migration_lib.checkpoint -- skip/resume safety behavior."""

import json

from migration_lib.checkpoint import (
    BATCH_STATUS_DONE,
    BATCH_STATUS_PENDING,
    Checkpoint,
    fingerprint_credit_batch,
    fingerprint_nft_batch,
)
from migration_lib.planning import CreditEntry


def test_fingerprint_nft_batch_is_order_independent():
    assert fingerprint_nft_batch([1, 2, 3]) == fingerprint_nft_batch([3, 1, 2])


def test_fingerprint_nft_batch_differs_for_different_tokens():
    assert fingerprint_nft_batch([1, 2, 3]) != fingerprint_nft_batch([1, 2, 4])


def test_fingerprint_credit_batch_is_order_sensitive():
    a = [CreditEntry("alice", "0xaa", 1), CreditEntry("bob", "0xbb", 2)]
    b = [CreditEntry("bob", "0xbb", 2), CreditEntry("alice", "0xaa", 1)]
    # Order matters here: it's what ends up in the actual transaction's
    # calldata, unlike the NFT batch fingerprint above.
    assert fingerprint_credit_batch(a) != fingerprint_credit_batch(b)


def test_fingerprint_credit_batch_differs_for_different_amounts():
    a = [CreditEntry("alice", "0xaa", 1)]
    b = [CreditEntry("alice", "0xaa", 2)]
    assert fingerprint_credit_batch(a) != fingerprint_credit_batch(b)


def test_fresh_checkpoint_has_no_done_batches(tmp_path):
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    assert not checkpoint.is_batch_done("nft", "anything")
    assert checkpoint.batch_status("token", "anything") is None


def test_mark_batch_pending_then_done_round_trip(tmp_path):
    path = tmp_path / "checkpoint.json"
    checkpoint = Checkpoint.load(path)

    checkpoint.mark_batch_pending("nft", "fp1", "0xtx1")
    assert checkpoint.batch_status("nft", "fp1")["status"] == BATCH_STATUS_PENDING
    assert not checkpoint.is_batch_done("nft", "fp1")

    checkpoint.mark_batch_done("nft", "fp1", "0xtx1")
    assert checkpoint.is_batch_done("nft", "fp1")


def test_save_writes_to_disk_and_load_restores_state(tmp_path):
    path = tmp_path / "checkpoint.json"
    checkpoint = Checkpoint.load(path)
    checkpoint.mark_batch_done("token", "fp-credit", "0xtx9")
    checkpoint.mark_legacy_source_set("nft")
    checkpoint.mark_glas_price_set()
    checkpoint.mark_glas_pool_minted(12345)

    assert path.exists()
    on_disk = json.loads(path.read_text())
    assert on_disk["batches"]["token"]["fp-credit"]["status"] == BATCH_STATUS_DONE

    reloaded = Checkpoint.load(path)
    assert reloaded.is_batch_done("token", "fp-credit")
    assert reloaded.data["legacy_source_set"]["nft"] is True
    assert reloaded.data["glas_setup"]["price_set"] is True
    assert reloaded.data["glas_setup"]["pool_minted_total_wei"] == 12345


def test_resume_skips_batches_already_marked_done(tmp_path):
    """A checkpoint with some batches marked complete causes those to be
    skipped on a second run -- the core resume-safety contract."""
    path = tmp_path / "checkpoint.json"
    first_run = Checkpoint.load(path)
    first_run.mark_batch_done("nft", fingerprint_nft_batch([1, 2, 3]), "0xtx1")

    second_run = Checkpoint.load(path)
    assert second_run.is_batch_done("nft", fingerprint_nft_batch([1, 2, 3]))
    # A different batch (different tokenIds) is NOT considered done.
    assert not second_run.is_batch_done("nft", fingerprint_nft_batch([4, 5, 6]))


def test_close_migration_tracked_per_contract(tmp_path):
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    checkpoint.mark_close_migration("token")
    assert checkpoint.data["close_migration"] == {
        "nft": False,
        "token": True,
        "glas": False,
    }


def test_fresh_checkpoint_has_no_posts_stamped(tmp_path):
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    assert not checkpoint.is_posts_stamped("nft", "anything")


def test_mark_posts_stamped_round_trip(tmp_path):
    path = tmp_path / "checkpoint.json"
    checkpoint = Checkpoint.load(path)
    checkpoint.mark_batch_done("nft", "fp1", "0xtx1")

    checkpoint.mark_posts_stamped("nft", "fp1", skipped_count=3)

    assert checkpoint.is_posts_stamped("nft", "fp1")
    assert checkpoint.batch_status("nft", "fp1")["posts_skipped"] == 3
    # Persisted to disk and restored on reload.
    reloaded = Checkpoint.load(path)
    assert reloaded.is_posts_stamped("nft", "fp1")
    assert reloaded.batch_status("nft", "fp1")["posts_skipped"] == 3


def test_posts_stamped_does_not_clobber_batch_status_or_tx_hash(tmp_path):
    """Stamping provenance must not lose the batch's confirmed status/
    tx_hash -- it's recorded on the SAME entry, not a separate bucket."""
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    checkpoint.mark_batch_done("nft", "fp1", "0xtx1")

    checkpoint.mark_posts_stamped("nft", "fp1", skipped_count=0)

    status = checkpoint.batch_status("nft", "fp1")
    assert status["status"] == BATCH_STATUS_DONE
    assert status["tx_hash"] == "0xtx1"
    assert status["posts_stamped"] is True


def test_mark_posts_stamped_before_batch_recorded_still_works(tmp_path):
    """Defensive: even if called before any mark_batch_* (shouldn't happen
    in practice, since stamping only runs after _run_checkpointed_batch),
    this must not raise a KeyError."""
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    checkpoint.mark_posts_stamped("nft", "fp-never-seen", skipped_count=1)
    assert checkpoint.is_posts_stamped("nft", "fp-never-seen")
