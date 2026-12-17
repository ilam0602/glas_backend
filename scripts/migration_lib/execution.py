"""Phase 2 (EXECUTE) of the migration driver -- only runs with `--execute`.

Every confirmed transaction is checkpointed immediately (see
`checkpoint.py`'s module docstring for why). Credit batches (TKN/GLAS) are
additionally pre-verified on-chain before being sent: if any sampled user
in the batch already has a nonzero V2 balance, this refuses to send that
batch and halts -- see `preverify_credit_batch_untouched`.

Nothing in this module ever catches a contract revert to decide whether a
one-time setup call (`setLegacySource`, `closeMigration`) has already run --
every such check reads the relevant getter first and skips proactively.
"""

import logging
import os
from typing import Any

from web3 import Web3
from web3.contract import Contract

from migration_lib.checkpoint import (
    Checkpoint,
    fingerprint_credit_batch,
    fingerprint_nft_batch,
)
from migration_lib.planning import CreditEntry, NftRecord
from migration_lib.post_provenance import stamp_batch_provenance

logger = logging.getLogger(__name__)

# "A small sample" per the task brief -- not exhaustive, just enough to
# catch a batch/checkpoint mismatch before spending real gas on it.
PRE_VERIFY_SAMPLE_SIZE = 5

# Gas-estimate buffer applied on top of `estimate_gas`, mirroring
# authensnap_server/server.py's `send_contract_transaction` safety margin.
GAS_ESTIMATE_BUFFER = 1.2

# Tip paid on every migration transaction. Deliberately simple/fixed (this
# is a one-off, operator-supervised admin script, not a high-throughput
# user-facing path) -- unlike server.py's panic-urgent mint pricing, there
# is no reason to race the network here. Env-overridable: on a quiet Sepolia
# even 0.1 gwei gets included within a block or two, and across ~45M gas of
# remaining batches the difference is real money on the signer balance.
PRIORITY_FEE_GWEI = float(os.getenv("MIGRATION_PRIORITY_FEE_GWEI", "2"))

# Base-fee circuit breaker: refuse to SEND while the network base fee is
# above this, instead of silently paying through a spike. Lesson from the
# 2026-12-03 run: the plan was estimated at a ~0.0004 gwei base fee, then
# Sepolia spiked to ~6.5 gwei mid-run and 8 batches burned ~0.86 ETH before
# the balance ran out. The migration is never urgent -- waiting out a spike
# is always the right call. Raise MIGRATION_MAX_BASE_FEE_GWEI explicitly to
# override.
MAX_BASE_FEE_GWEI = float(os.getenv("MIGRATION_MAX_BASE_FEE_GWEI", "1"))


class MigrationSafetyError(Exception):
    """Raised when execution must halt for a human to inspect state."""


class TransactionSender:
    """Signs, sends, and confirms target-chain transactions.

    Isolated behind this class so tests can substitute a fake sender
    without touching real web3/eth-account internals -- the hard
    requirement that no test may perform a live RPC call applies to
    everything built on top of this class.
    """

    def __init__(self, w3: Web3, account: Any, chain_id: int):
        self._w3 = w3
        self._account = account
        self._chain_id = chain_id

    @property
    def address(self) -> str:
        """The signer's address."""
        return self._account.address

    @property
    def w3(self) -> Web3:
        """The Web3 instance this sender sends/waits on."""
        return self._w3

    def send(self, fn_call: Any, gas_floor: int) -> str:
        """Builds, signs, and sends one contract call. Does NOT wait.

        Args:
            fn_call: A bound, unsent contract function call (e.g.
                `contract.functions.migrateBatchCredit(...)`).
            gas_floor: Minimum gas limit to use if the live estimate is
                lower (mirrors `server.py`'s `send_contract_transaction`
                floor-not-fallback pattern).

        Returns:
            The sent transaction's hex hash.
        """
        estimated = fn_call.estimate_gas({"from": self._account.address})
        gas_limit = max(int(estimated * GAS_ESTIMATE_BUFFER), gas_floor)

        nonce = self._w3.eth.get_transaction_count(
            self._account.address, "pending"
        )
        base_fee = self._w3.eth.get_block("latest")["baseFeePerGas"]
        max_base_fee = self._w3.to_wei(MAX_BASE_FEE_GWEI, "gwei")
        if base_fee > max_base_fee:
            raise MigrationSafetyError(
                f"Network base fee {base_fee / 1e9:.3f} gwei is above the "
                f"migration ceiling {MAX_BASE_FEE_GWEI} gwei -- refusing to "
                "send into a fee spike. The run is checkpointed; re-run once "
                "the base fee settles, or raise MIGRATION_MAX_BASE_FEE_GWEI "
                "to accept the cost."
            )
        priority_fee = self._w3.to_wei(PRIORITY_FEE_GWEI, "gwei")
        max_fee = base_fee * 2 + priority_fee

        txn = fn_call.build_transaction(
            {
                "from": self._account.address,
                "nonce": nonce,
                "chainId": self._chain_id,
                "gas": gas_limit,
                "maxFeePerGas": max_fee,
                "maxPriorityFeePerGas": priority_fee,
            }
        )
        signed = self._w3.eth.account.sign_transaction(txn, self._account.key)
        tx_hash = self._w3.eth.send_raw_transaction(signed.raw_transaction)
        tx_hash_hex = tx_hash.hex()
        logger.info("Sent tx %s", tx_hash_hex)
        return tx_hash_hex

    def wait(self, tx_hash_hex: str) -> dict[str, Any]:
        """Waits for a transaction's receipt and validates it succeeded.

        Args:
            tx_hash_hex: The transaction hash to wait on.

        Returns:
            The transaction receipt (as a plain dict).

        Raises:
            MigrationSafetyError: If the transaction reverted (status 0).
        """
        receipt = self._w3.eth.wait_for_transaction_receipt(
            tx_hash_hex, timeout=300
        )
        if receipt["status"] != 1:
            raise MigrationSafetyError(
                f"Transaction {tx_hash_hex} reverted (status 0). Halting -- "
                "inspect on-chain state before retrying anything."
            )
        logger.info("Confirmed tx %s in block %s", tx_hash_hex, receipt["blockNumber"])
        return dict(receipt)


def resolve_pending_batch(w3: Web3, tx_hash: str) -> None:
    """Resolves a batch the checkpoint marked "pending" from a prior run.

    Never auto-resends or auto-cancels: a stuck/failed/dropped transaction
    after a crash needs a human to look at it, not an automatic guess.

    Args:
        w3: Web3 instance for the chain the tx was sent on.
        tx_hash: The previously-sent transaction's hash.

    Raises:
        MigrationSafetyError: If no receipt is found, or the receipt shows
            the transaction reverted.
    """
    try:
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except Exception as exc:  # e.g. web3's TransactionNotFound
        raise MigrationSafetyError(
            f"Checkpoint has batch tx {tx_hash} marked pending from a "
            "previous run, but no receipt was found on-chain (still "
            "pending, dropped, or replaced). Refusing to guess -- inspect "
            f"{tx_hash} manually before re-running this script."
        ) from exc
    if receipt["status"] != 1:
        raise MigrationSafetyError(
            f"Checkpoint has batch tx {tx_hash} marked pending from a "
            "previous run, and it reverted on-chain (status 0). Refusing "
            "to proceed automatically -- inspect on-chain state before "
            "retrying."
        )


def preverify_credit_batch_untouched(
    contract: Contract, entries: list[CreditEntry]
) -> None:
    """Refuses a credit batch if any sampled user already has V2 balance.

    Reads a small sample of the batch's users' V2 `getVirtualBalance` --
    if ANY of them is already nonzero, this halts rather than guessing
    whether it's safe to credit on top (could be checkpoint/plan drift, or
    something else having already credited this user on V2).

    Args:
        contract: Bound V2 Token or Glas contract.
        entries: The batch about to be sent.

    Raises:
        MigrationSafetyError: If any sampled user already has nonzero
            balance on the target contract.
    """
    for entry in entries[:PRE_VERIFY_SAMPLE_SIZE]:
        balance = contract.functions.getVirtualBalance(
            Web3.to_bytes(hexstr=entry.user_id_hash)
        ).call()
        if balance:
            raise MigrationSafetyError(
                "Refusing to run credit batch: sampled user "
                f"{entry.user_id!r} ({entry.user_id_hash}) already has a "
                f"nonzero V2 balance ({balance}). This usually means the "
                "batch plan drifted from a prior partially-completed run, "
                "or the user was credited by something else. Inspect "
                "on-chain state and the checkpoint file before retrying."
            )


def _run_checkpointed_batch(
    sender: TransactionSender,
    checkpoint: Checkpoint,
    kind: str,
    fingerprint: str,
    build_fn_call: Any,
    gas_floor: int,
) -> None:
    """Shared send -> checkpoint-pending -> wait -> checkpoint-done flow."""
    status = checkpoint.batch_status(kind, fingerprint)
    if status and status["status"] == "done":
        return
    if status and status["status"] == "pending":
        resolve_pending_batch(sender.w3, status["tx_hash"])
        checkpoint.mark_batch_done(kind, fingerprint, status["tx_hash"])
        return

    tx_hash = sender.send(build_fn_call(), gas_floor)
    checkpoint.mark_batch_pending(kind, fingerprint, tx_hash)
    sender.wait(tx_hash)
    checkpoint.mark_batch_done(kind, fingerprint, tx_hash)


def run_nft_batches(
    nft_contract: Contract,
    batches: list[list[NftRecord]],
    kind: str,
    sender: TransactionSender,
    checkpoint: Checkpoint,
    gas_floor: int = 2_000_000,
    *,
    firestore_db: Any = None,
    target_contract_address: str | None = None,
    target_chain_id: int | None = None,
    source_contract_address: str | None = None,
    source_chain_id: int | None = None,
) -> int:
    """Sends every NFT migration batch of one kind ("virtual" or "address").

    After each batch is confirmed (whether newly sent, resumed from
    "pending", or already "done" from a prior run), merge-sets migration
    provenance onto every batch tokenId's `posts/{tokenId}` doc -- see
    `migration_lib.post_provenance`. This only runs when `firestore_db` is
    given; pass it (plus the four address/chain-id args) for a real
    migration run. Stamping is itself checkpointed (`posts_stamped`) at the
    same per-batch granularity as the on-chain confirmation, so re-running
    this after a crash never re-stamps a batch that was already stamped --
    harmless (merge-set) but wasteful against Firestore.

    Args:
        nft_contract: Bound V2 AuthenSnap contract.
        batches: Chunks of at most `MAX_MIGRATION_BATCH_SIZE` (40)
            `NftRecord`s, all of the same `kind`.
        kind: "virtual" or "address" -- selects which migrate function to
            call.
        sender: A `TransactionSender` bound to the target chain.
        checkpoint: The run's `Checkpoint`.
        gas_floor: Minimum gas limit per batch transaction.
        firestore_db: A WRITE-capable Firestore client. Posts provenance
            stamping is skipped entirely (no Firestore access at all) when
            this is None.
        target_contract_address: The V2 AuthenSnap address tokens now live
            on. Required when `firestore_db` is given.
        target_chain_id: The V2 target chain id. Required when
            `firestore_db` is given.
        source_contract_address: The V1 AuthenSnap address tokens migrated
            from. Required when `firestore_db` is given.
        source_chain_id: The V1 source chain id. Required when
            `firestore_db` is given.

    Returns:
        Total count of tokenIds across every batch that had no
        `posts/{tokenId}` doc to stamp (always 0 if `firestore_db` is None).
    """
    total_skipped = 0
    for batch in batches:
        token_ids = [r.token_id for r in batch]
        fingerprint = fingerprint_nft_batch(token_ids)

        if kind == "virtual":
            def build_fn_call(batch=batch, token_ids=token_ids):
                return nft_contract.functions.migrateMintToVirtualBatch(
                    token_ids,
                    [Web3.to_bytes(hexstr=r.user_id_hash) for r in batch],
                    [r.image_link for r in batch],
                )
        else:
            def build_fn_call(batch=batch, token_ids=token_ids):
                return nft_contract.functions.migrateMintToAddressBatch(
                    token_ids,
                    [Web3.to_checksum_address(r.recipient) for r in batch],
                    [r.image_link for r in batch],
                )

        _run_checkpointed_batch(
            sender, checkpoint, "nft", fingerprint, build_fn_call, gas_floor
        )

        if firestore_db is not None and not checkpoint.is_posts_stamped(
            "nft", fingerprint
        ):
            skipped = stamp_batch_provenance(
                firestore_db,
                token_ids,
                target_contract_address,
                target_chain_id,
                source_contract_address,
                source_chain_id,
            )
            checkpoint.mark_posts_stamped("nft", fingerprint, skipped)
            total_skipped += skipped
    return total_skipped


def run_credit_batches(
    contract: Contract,
    batches: list[list[CreditEntry]],
    kind: str,
    sender: TransactionSender,
    checkpoint: Checkpoint,
    gas_floor: int = 2_000_000,
) -> None:
    """Sends every TKN or GLAS credit batch, pre-verifying each first.

    Args:
        contract: Bound V2 Token or Glas contract.
        batches: Chunks of at most `MAX_MIGRATION_BATCH_SIZE` (500)
            `CreditEntry` objects.
        kind: "token" or "glas" -- used as the checkpoint bucket key.
        sender: A `TransactionSender` bound to the target chain.
        checkpoint: The run's `Checkpoint`.
        gas_floor: Minimum gas limit per batch transaction.
    """
    for batch in batches:
        fingerprint = fingerprint_credit_batch(batch)
        status = checkpoint.batch_status(kind, fingerprint)
        if status and status["status"] == "done":
            continue
        if status and status["status"] == "pending":
            resolve_pending_batch(sender.w3, status["tx_hash"])
            checkpoint.mark_batch_done(kind, fingerprint, status["tx_hash"])
            continue

        preverify_credit_batch_untouched(contract, batch)

        def build_fn_call(batch=batch):
            return contract.functions.migrateBatchCredit(
                [Web3.to_bytes(hexstr=e.user_id_hash) for e in batch],
                [e.amount_wei for e in batch],
            )

        _run_checkpointed_batch(
            sender, checkpoint, kind, fingerprint, build_fn_call, gas_floor
        )


def ensure_legacy_source_set(
    contract: Contract,
    contract_key: str,
    source_address: str,
    source_chain_id: int,
    sender: TransactionSender,
    checkpoint: Checkpoint,
    gas_floor: int = 100_000,
) -> None:
    """Calls `setLegacySource` exactly once per contract.

    Determined by reading the relevant getter first -- NEVER by catching
    the on-chain revert a second call would produce (hard requirement).

    Args:
        contract: Bound V2 contract (AuthenSnap, Token, or Glas).
        contract_key: "nft", "token", or "glas".
        source_address: The V1 contract's address.
        source_chain_id: The V1 contract's chain id.
        sender: A `TransactionSender` bound to the target chain.
        checkpoint: The run's `Checkpoint`.
        gas_floor: Minimum gas limit for this call.
    """
    if _is_legacy_source_set(contract, contract_key):
        checkpoint.mark_legacy_source_set(contract_key)
        return

    fn_call = contract.functions.setLegacySource(
        Web3.to_checksum_address(source_address), source_chain_id
    )
    tx_hash = sender.send(fn_call, gas_floor)
    sender.wait(tx_hash)
    checkpoint.mark_legacy_source_set(contract_key)


def _is_legacy_source_set(contract: Contract, contract_key: str) -> bool:
    """Reads whether `setLegacySource` has already run for one contract.

    AuthenSnap exposes `legacyContract()`/`legacyChainId()` but no explicit
    boolean getter -- a zero `legacyContract()` means unset. Token/Glas
    both expose an explicit `legacySourceSet()` bool getter.
    """
    if contract_key == "nft":
        zero_address = "0x0000000000000000000000000000000000000000"
        return contract.functions.legacyContract().call() != zero_address
    return contract.functions.legacySourceSet().call()


def ensure_glas_setup(
    glas_contract: Contract,
    v1_price_usd_wei: int,
    total_glas_amount_wei: int,
    sender: TransactionSender,
    checkpoint: Checkpoint,
) -> None:
    """Carries over the V1 GLAS price and pre-funds the V2 pool.

    `migrateBatchCredit` on Glas debits pool backing and never mints (see
    `token_sc/docs/MIGRATION-V2.md`), so the pool must be funded via
    `mintToPool` before any Glas credit batch runs.

    Both calls here are safe to repeat if the script is interrupted
    mid-run: `setPrice` is a plain idempotent assignment (setting the same
    price twice is a no-op in effect), and over-calling `mintToPool` only
    ever leaves EXTRA backing in the pool (it never credits any user
    balance), which is harmless to the Glas solvency invariant -- unlike
    the credit/NFT batches, this does not need pending-tx tracking to stay
    safe across a crash-and-resume.

    Args:
        glas_contract: Bound V2 Glas contract.
        v1_price_usd_wei: V1 Glas's `glasPriceUsd`, to carry over as-is.
        total_glas_amount_wei: Sum of every GLAS credit entry in the plan.
        sender: A `TransactionSender` bound to the target chain.
        checkpoint: The run's `Checkpoint`.
    """
    if not checkpoint.data["glas_setup"]["price_set"]:
        tx_hash = sender.send(
            glas_contract.functions.setPrice(v1_price_usd_wei), 60_000
        )
        sender.wait(tx_hash)
        checkpoint.mark_glas_price_set()

    minted_so_far = checkpoint.data["glas_setup"]["pool_minted_total_wei"]
    if minted_so_far < total_glas_amount_wei:
        remaining = total_glas_amount_wei - minted_so_far
        tx_hash = sender.send(
            glas_contract.functions.mintToPool(remaining), 100_000
        )
        sender.wait(tx_hash)
        checkpoint.mark_glas_pool_minted(total_glas_amount_wei)


def ensure_migration_closed(
    contract: Contract,
    contract_key: str,
    sender: TransactionSender,
    checkpoint: Checkpoint,
    gas_floor: int = 60_000,
) -> None:
    """Calls `closeMigration()`, determined by reading `migrationOpen()`.

    AuthenSnap's `closeMigration` is idempotent per its own docs, but
    Token/Glas's is one-time/irreversible (reverts "Migration already
    closed" on a second call) -- reading the getter first is correct and
    safe for all three, so the same proactive-skip pattern is applied
    uniformly rather than relying on each contract's differing revert
    behavior.

    Args:
        contract: Bound V2 contract (AuthenSnap, Token, or Glas).
        contract_key: "nft", "token", or "glas".
        sender: A `TransactionSender` bound to the target chain.
        checkpoint: The run's `Checkpoint`.
        gas_floor: Minimum gas limit for this call.
    """
    if not contract.functions.migrationOpen().call():
        checkpoint.mark_close_migration(contract_key)
        return

    tx_hash = sender.send(contract.functions.closeMigration(), gas_floor)
    sender.wait(tx_hash)
    checkpoint.mark_close_migration(contract_key)
