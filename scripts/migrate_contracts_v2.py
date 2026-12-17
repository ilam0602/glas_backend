"""Migrates V1 on-chain state (AuthenSnap NFTs, Token/Glas virtual balances)
to freshly deployed V2 contracts.

Supports both a same-chain rehearsal (Sepolia V1 -> Sepolia V2) and a
cross-chain cutover (Sepolia V1 -> mainnet V2) by taking fully separate
source and target RPC endpoints/web3 instances/signers. See
`scripts/MIGRATION_RUNBOOK.md` for the full operator runbook -- read that
before running this for real.

THIS SCRIPT DEFAULTS TO A PLAN-ONLY DRY RUN. It never sends a target-chain
transaction, and never writes to Firestore, unless `--execute` is passed
(the sole Firestore write is merge-setting migration provenance onto
`posts/{tokenId}` after each confirmed NFT batch -- see
`migration_lib/post_provenance.py` and MIGRATION_RUNBOOK.md's "Firestore
posts/{tokenId} provenance" section). It never writes to the server's live
root ABI files (`AuthenSnap.json`/`Token.json`/`Glas.json`) or `.env` --
those are read read-only as the V1 ABI source (see
`migration_lib/contracts.py`).

CLI flags (every one also documented in `migration_lib/config.py`'s
`build_arg_parser`):

    --source-rpc              Source-chain RPC URL. Default: $SEPOLIA_RPC_URL.
    --source-nft              V1 AuthenSnap address. Default: $CONTRACT_ADDRESS.
    --source-token            V1 Token address. Default: $TOKEN_CONTRACT_ADDRESS.
    --source-glas             V1 Glas address. Default: $GLAS_CONTRACT_ADDRESS.
    --target-rpc              Target-chain RPC URL. REQUIRED, no default.
    --target-nft              V2 AuthenSnap address. REQUIRED, no default.
    --target-token            V2 Token address. REQUIRED, no default.
    --target-glas             V2 Glas address. REQUIRED, no default.
    --target-key              Env var NAME holding the target chain's signing
                               key. Default: PRIVATE_KEY.
    --balances-from           "firestore" (default) or "chain". Governs TKN
                               only -- GLAS always reads the V1 chain (see
                               migration_lib/planning.py's module docstring).
    --checkpoint              Checkpoint file path. Default:
                               scripts/migration_checkpoint.json.
    --execute                 Send real target-chain transactions. Default off.
    --close-migration         Call closeMigration() on all 3 target contracts.
                               Separate from --execute; never implied by it.
    --verify-only             Run phase 3 standalone; skip planning/execution.
    --i-understand-mainnet-costs  Required (with --execute) when target
                               chainId == 1.

Example dry run (plan only, no transactions, safe to run anytime):

    python scripts/migrate_contracts_v2.py \\
        --target-rpc https://sepolia.infura.io/v3/<key> \\
        --target-nft 0x... --target-token 0x... --target-glas 0x...
"""

import logging
import sys
from pathlib import Path
from typing import Any

# Allow `python scripts/migrate_contracts_v2.py` to import the
# `migration_lib` package regardless of invocation cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from migration_lib.checkpoint import Checkpoint
from migration_lib.config import ConfigError, MigrationConfig, load_config
from migration_lib.contracts import connect, get_contract, load_v1_abi, load_v2_abi
from migration_lib.cost_estimate import cost_estimate_to_dict, estimate_cost
from migration_lib.execution import (
    MigrationSafetyError,
    TransactionSender,
    ensure_glas_setup,
    ensure_legacy_source_set,
    ensure_migration_closed,
    run_credit_batches,
    run_nft_batches,
)
from migration_lib.firestore_source import enumerate_known_user_ids, init_firestore
from migration_lib.planning import (
    MigrationPlan,
    build_glas_entries,
    build_token_entries,
    chunk_list,
    enumerate_v1_nfts,
    load_plan,
    plan_output_path,
    print_plan_summary,
    save_plan,
)
from migration_lib.verification import report, run_verification

logger = logging.getLogger(__name__)

NFT_BATCH_SIZE = 40  # AuthenSnap V2 MAX_MIGRATION_BATCH_SIZE
CREDIT_BATCH_SIZE = 500  # Token/Glas V2 MAX_MIGRATION_BATCH_SIZE
MAINNET_CHAIN_ID = 1


def _build_plan(config: MigrationConfig, firestore_db: Any) -> MigrationPlan:
    """Runs Phase 1 (PLAN): enumerates V1 state into a `MigrationPlan`.

    Args:
        config: The resolved run configuration.
        firestore_db: A Firestore client (real or fake), used read-only here
            via `firestore_source.enumerate_known_user_ids` /
            `read_earned_balance`.

    Returns:
        A `MigrationPlan` with every field except `cost_estimate` filled in
        (the cost estimate needs the target signer's address, resolved by
        the caller).
    """
    source_w3 = connect(config.source_rpc)
    source_nft = get_contract(source_w3, config.source_nft, load_v1_abi("nft"))
    source_token = get_contract(source_w3, config.source_token, load_v1_abi("token"))
    source_glas = get_contract(source_w3, config.source_glas, load_v1_abi("glas"))

    source_chain_id = source_w3.eth.chain_id

    user_ids = enumerate_known_user_ids(firestore_db)

    nft_records = enumerate_v1_nfts(source_nft, config.source_nft)
    token_entries = build_token_entries(
        user_ids, firestore_db, source_token, config.balances_from
    )
    glas_entries = build_glas_entries(user_ids, source_glas)

    glas_v1_price_usd_wei = source_glas.functions.glasPriceUsd().call()
    glas_v1_pool_balance_wei = source_glas.functions.getPoolBalance().call()

    return MigrationPlan(
        source_nft=config.source_nft,
        source_token=config.source_token,
        source_glas=config.source_glas,
        target_nft=config.target_nft,
        target_token=config.target_token,
        target_glas=config.target_glas,
        source_chain_id=source_chain_id,
        nft_records=nft_records,
        token_entries=token_entries,
        glas_entries=glas_entries,
        glas_v1_price_usd_wei=glas_v1_price_usd_wei,
        glas_v1_pool_balance_wei=glas_v1_pool_balance_wei,
    )


def _run_execute_phase(
    config: MigrationConfig,
    plan: MigrationPlan,
    checkpoint: Checkpoint,
    target_w3,
    target_nft,
    target_token,
    target_glas,
    sender: TransactionSender,
    firestore_db: Any,
    target_chain_id: int,
) -> None:
    """Runs Phase 2 (EXECUTE): sends every migration transaction.

    Args:
        config: The resolved run configuration.
        plan: The Phase 1 plan to replay.
        checkpoint: The run's `Checkpoint` (saved after every confirmed tx).
        target_w3: Web3 instance for the target chain.
        target_nft, target_token, target_glas: Bound V2 contracts.
        sender: A `TransactionSender` bound to the target chain.
        firestore_db: A WRITE-capable Firestore client, used to merge-set
            `posts/{tokenId}` migration provenance after each confirmed NFT
            batch (see `migration_lib.post_provenance`).
        target_chain_id: The V2 target chain id, stamped onto each migrated
            post doc's `chainId` field.
    """
    ensure_legacy_source_set(
        target_nft, "nft", config.source_nft, plan.source_chain_id, sender, checkpoint
    )
    ensure_legacy_source_set(
        target_token,
        "token",
        config.source_token,
        plan.source_chain_id,
        sender,
        checkpoint,
    )
    ensure_legacy_source_set(
        target_glas, "glas", config.source_glas, plan.source_chain_id, sender, checkpoint
    )

    virtual_batches = chunk_list(plan.virtual_nft_records, NFT_BATCH_SIZE)
    address_batches = chunk_list(plan.address_nft_records, NFT_BATCH_SIZE)
    posts_skipped = 0
    posts_skipped += run_nft_batches(
        target_nft,
        virtual_batches,
        "virtual",
        sender,
        checkpoint,
        firestore_db=firestore_db,
        target_contract_address=plan.target_nft,
        target_chain_id=target_chain_id,
        source_contract_address=plan.source_nft,
        source_chain_id=plan.source_chain_id,
    )
    posts_skipped += run_nft_batches(
        target_nft,
        address_batches,
        "address",
        sender,
        checkpoint,
        firestore_db=firestore_db,
        target_contract_address=plan.target_nft,
        target_chain_id=target_chain_id,
        source_contract_address=plan.source_nft,
        source_chain_id=plan.source_chain_id,
    )
    if posts_skipped:
        logger.info(
            "posts/{tokenId} provenance: %d migrated tokenId(s) had no "
            "existing post doc and were skipped (expected for "
            "externally-held tokens).",
            posts_skipped,
        )

    ensure_glas_setup(
        target_glas, plan.glas_v1_price_usd_wei, plan.glas_total_wei, sender, checkpoint
    )

    token_batches = chunk_list(plan.token_entries, CREDIT_BATCH_SIZE)
    run_credit_batches(target_token, token_batches, "token", sender, checkpoint)

    glas_batches = chunk_list(plan.glas_entries, CREDIT_BATCH_SIZE)
    run_credit_batches(target_glas, glas_batches, "glas", sender, checkpoint)

    if config.close_migration:
        ensure_migration_closed(target_nft, "nft", sender, checkpoint)
        ensure_migration_closed(target_token, "token", sender, checkpoint)
        ensure_migration_closed(target_glas, "glas", sender, checkpoint)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.

    Args:
        argv: Argument list (defaults to `sys.argv[1:]`).

    Returns:
        Process exit code (0 success, nonzero on config/safety/verification
        failure).
    """
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    try:
        config = load_config(argv)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    target_w3 = connect(config.target_rpc)
    target_nft = get_contract(target_w3, config.target_nft, load_v2_abi("nft"))
    target_token = get_contract(target_w3, config.target_token, load_v2_abi("token"))
    target_glas = get_contract(target_w3, config.target_glas, load_v2_abi("glas"))

    if config.verify_only:
        # Posts provenance verification is best-effort here: --verify-only
        # historically never touched Firestore at all (every other check is
        # purely on-chain), so a missing FIREBASE_SERVICE_ACCOUNT_JSON
        # degrades to skipping just the new posts/{tokenId} checks rather
        # than failing the whole command.
        try:
            firestore_db = init_firestore()
        except RuntimeError as exc:
            firestore_db = None
            print(
                f"Firestore not configured ({exc}); skipping posts/"
                "{tokenId} provenance verification.",
                file=sys.stderr,
            )
        plan = load_plan(plan_output_path(config.checkpoint_path))
        passed = report(
            run_verification(
                plan,
                target_nft,
                target_token,
                target_glas,
                firestore_db=firestore_db,
                target_chain_id=target_w3.eth.chain_id,
            )
        )
        return 0 if passed else 1

    # PHASE 1 -- always runs. Firestore is already a hard requirement here
    # (enumerate_known_user_ids), so init_firestore() is never guarded for
    # the execute path the way it is above for --verify-only.
    firestore_db = init_firestore()
    plan = _build_plan(config, firestore_db)

    account = target_w3.eth.account.from_key(config.target_private_key)
    target_chain_id = target_w3.eth.chain_id
    plan.cost_estimate = _cost_estimate_dict(target_w3, plan, account.address)

    print_plan_summary(plan)
    save_plan(plan, plan_output_path(config.checkpoint_path))

    if not config.execute:
        print(
            "[DRY RUN] No transactions were sent. Re-run with --execute to "
            "perform the migration (see scripts/MIGRATION_RUNBOOK.md first)."
        )
        return 0

    if target_chain_id == MAINNET_CHAIN_ID and not config.i_understand_mainnet_costs:
        print(
            "Refusing to proceed: target chainId is 1 (mainnet). Re-run "
            "with --i-understand-mainnet-costs in addition to --execute. "
            f"Estimated cost: {plan.cost_estimate['total_eth']:.5f} ETH.",
            file=sys.stderr,
        )
        return 2

    checkpoint = Checkpoint.load(config.checkpoint_path)
    sender = TransactionSender(target_w3, account, target_chain_id)

    try:
        _run_execute_phase(
            config,
            plan,
            checkpoint,
            target_w3,
            target_nft,
            target_token,
            target_glas,
            sender,
            firestore_db,
            target_chain_id,
        )
    except MigrationSafetyError as exc:
        print(f"HALTED: {exc}", file=sys.stderr)
        return 1

    # PHASE 3 -- always runs after a real execute.
    passed = report(
        run_verification(
            plan,
            target_nft,
            target_token,
            target_glas,
            firestore_db=firestore_db,
            target_chain_id=target_chain_id,
        )
    )
    return 0 if passed else 1


def _cost_estimate_dict(target_w3, plan: MigrationPlan, signer_address: str) -> dict:
    """Builds the Phase 1 cost estimate as a plain dict for the plan."""
    estimate = estimate_cost(
        target_w3,
        virtual_count=len(plan.virtual_nft_records),
        address_count=len(plan.address_nft_records),
        token_entry_count=len(plan.token_entries),
        glas_entry_count=len(plan.glas_entries),
        signer_address=signer_address,
    )
    return cost_estimate_to_dict(estimate)


if __name__ == "__main__":
    sys.exit(main())
