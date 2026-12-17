"""Checkpoint persistence for the migration driver.

`migrateBatchCredit` is NOT idempotent (see
`token_sc/docs/MIGRATION-V2.md`) -- re-running a batch that already landed
on-chain would double-credit every user in it. This module is the single
source of truth for "has this batch already been sent", and MUST be saved
to disk after every confirmed transaction, not just at phase boundaries --
see `scripts/migration_lib/execution.py` for where that happens.

AuthenSnap migration batches are naturally idempotent-safe on-chain
(duplicate tokenId reverts the whole batch), but are checkpointed here too,
to avoid needlessly burning gas re-sending an all-revert retry.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

BATCH_STATUS_PENDING = "pending"  # tx sent, not yet confirmed
BATCH_STATUS_DONE = "done"  # tx confirmed successful

_BATCH_KINDS = ("nft", "token", "glas")


def fingerprint_nft_batch(token_ids: list[int]) -> str:
    """Computes a stable identity for an NFT migration batch.

    Based purely on the batch's tokenIds (order-independent) -- these are
    the unique, immutable keys of what's being migrated.

    Args:
        token_ids: The tokenIds in the batch.

    Returns:
        A hex digest stable across runs given the same tokenIds.
    """
    payload = json.dumps(sorted(token_ids))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def fingerprint_credit_batch(entries: list[Any]) -> str:
    """Computes a stable identity for a credit-migration batch.

    Order-sensitive: a batch is defined by the exact (userIdHash, amount)
    pairs in the exact order they'd be submitted in the transaction, since
    that is what ends up immutably on-chain.

    Args:
        entries: A list of objects exposing `.user_id_hash` (hex str) and
            `.amount_wei` (int) -- i.e. `planning.CreditEntry` instances.

    Returns:
        A hex digest stable across runs given the same ordered entries.
    """
    payload = json.dumps([[e.user_id_hash, e.amount_wei] for e in entries])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Checkpoint:
    """In-memory + on-disk checkpoint state for one migration run.

    Call `.save()` (several mutator methods do this automatically)
    immediately after any state-changing update -- notably after every
    confirmed (or newly pending) transaction. Never batch up multiple
    state changes before saving; a crash between two unsaved changes must
    never be able to lose track of a transaction that already landed
    on-chain.
    """

    def __init__(self, path: Path, data: dict[str, Any] | None = None):
        self.path = path
        self.data = data if data is not None else self._empty()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "version": 1,
            "legacy_source_set": {"nft": False, "token": False, "glas": False},
            "glas_setup": {"price_set": False, "pool_minted_total_wei": 0},
            "batches": {kind: {} for kind in _BATCH_KINDS},
            "close_migration": {"nft": False, "token": False, "glas": False},
        }

    @classmethod
    def load(cls, path: Path) -> "Checkpoint":
        """Loads a checkpoint from disk, or starts fresh if absent.

        Args:
            path: Checkpoint file path.

        Returns:
            A `Checkpoint` instance bound to `path`.
        """
        if path.exists():
            with path.open("r") as handle:
                return cls(path, json.load(handle))
        return cls(path)

    def save(self) -> None:
        """Atomically writes the checkpoint to disk (write-tmp + replace)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp_path.open("w") as handle:
            json.dump(self.data, handle, indent=2, sort_keys=True)
        tmp_path.replace(self.path)

    def batch_status(self, kind: str, fingerprint: str) -> dict[str, Any] | None:
        """Returns the stored status dict for a batch, or None if unseen."""
        return self.data["batches"][kind].get(fingerprint)

    def is_batch_done(self, kind: str, fingerprint: str) -> bool:
        """Returns True iff this exact batch is recorded as confirmed."""
        status = self.batch_status(kind, fingerprint)
        return bool(status and status.get("status") == BATCH_STATUS_DONE)

    def mark_batch_pending(self, kind: str, fingerprint: str, tx_hash: str) -> None:
        """Records a batch as sent (tx_hash known, receipt not yet seen)."""
        self.data["batches"][kind][fingerprint] = {
            "status": BATCH_STATUS_PENDING,
            "tx_hash": tx_hash,
        }
        self.save()

    def mark_batch_done(self, kind: str, fingerprint: str, tx_hash: str) -> None:
        """Records a batch as confirmed successful on-chain."""
        self.data["batches"][kind][fingerprint] = {
            "status": BATCH_STATUS_DONE,
            "tx_hash": tx_hash,
        }
        self.save()

    def is_posts_stamped(self, kind: str, fingerprint: str) -> bool:
        """True iff posts/{tokenId} provenance stamping already ran for this
        exact NFT batch (see `migration_lib.post_provenance`). Tracked
        per-batch, same granularity as the on-chain confirmation itself, so
        a resumed run skips a merge-set that already happened -- harmless to
        repeat (it's an idempotent merge), but wasteful against Firestore."""
        status = self.batch_status(kind, fingerprint)
        return bool(status and status.get("posts_stamped"))

    def mark_posts_stamped(self, kind: str, fingerprint: str, skipped_count: int) -> None:
        """Records that posts/{tokenId} provenance stamping ran for this
        batch. `skipped_count` is how many of the batch's tokenIds had no
        posts/{tokenId} doc to stamp (externally-held tokens never saved as
        an app post) -- kept for the operator-facing run summary."""
        entry = self.data["batches"][kind].setdefault(fingerprint, {})
        entry["posts_stamped"] = True
        entry["posts_skipped"] = skipped_count
        self.save()

    def mark_legacy_source_set(self, contract_key: str) -> None:
        """Records that `setLegacySource` is set for one target contract."""
        self.data["legacy_source_set"][contract_key] = True
        self.save()

    def mark_close_migration(self, contract_key: str) -> None:
        """Records that `closeMigration` has run for one target contract."""
        self.data["close_migration"][contract_key] = True
        self.save()

    def mark_glas_price_set(self) -> None:
        """Records that the V2 Glas price has been carried over from V1."""
        self.data["glas_setup"]["price_set"] = True
        self.save()

    def mark_glas_pool_minted(self, total_wei: int) -> None:
        """Records the cumulative amount minted into the V2 Glas pool."""
        self.data["glas_setup"]["pool_minted_total_wei"] = total_wei
        self.save()
