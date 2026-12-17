"""CLI argument parsing and configuration for the V1 -> V2 migration driver.

Every CLI flag is documented here AND in `migrate_contracts_v2.py`'s module
docstring (operator-facing copy); keep the two in sync if a flag changes.
"""

import argparse
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# authensnap_server/ -- two levels up from this file
# (scripts/migration_lib/config.py).
SERVER_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CHECKPOINT_PATH = SERVER_ROOT / "scripts" / "migration_checkpoint.json"

BALANCES_FROM_CHOICES = ("firestore", "chain")


class ConfigError(Exception):
    """Raised when CLI args / env vars don't resolve to a usable config."""


@dataclass(frozen=True)
class MigrationConfig:
    """Resolved configuration for one migration run.

    Attributes:
        source_rpc: RPC URL for the chain the V1 contracts live on.
        source_nft: V1 AuthenSnap contract address.
        source_token: V1 Token contract address.
        source_glas: V1 Glas contract address.
        target_rpc: RPC URL for the chain the V2 contracts are deployed to.
        target_nft: V2 AuthenSnap contract address.
        target_token: V2 Token contract address.
        target_glas: V2 Glas contract address.
        target_key_env_name: Name of the env var holding the TARGET chain's
            signing private key (not the key itself -- see
            `target_private_key`).
        target_private_key: The resolved private key value, or None if
            `--verify-only` was passed and the env var isn't set (verify
            needs no signer).
        balances_from: "firestore" (default, authoritative for TKN) or
            "chain" (verify/fallback mode for TKN only -- see
            `migration_lib/planning.py`'s module docstring for why GLAS is
            always read from chain regardless of this flag).
        checkpoint_path: Where to read/write the migration checkpoint file.
        execute: Whether to actually send target-chain transactions.
        close_migration: Whether to call `closeMigration()` on all three
            target contracts, once migration batches are done. Never
            implied by `execute` alone.
        verify_only: Run phase 3 (verification) standalone, skipping
            planning/execution entirely.
        i_understand_mainnet_costs: Required, in addition to `execute`,
            when the target chain's id is 1 (mainnet).
    """

    source_rpc: str
    source_nft: str
    source_token: str
    source_glas: str
    target_rpc: str
    target_nft: str
    target_token: str
    target_glas: str
    target_key_env_name: str
    target_private_key: str | None
    balances_from: str
    checkpoint_path: Path
    execute: bool
    close_migration: bool
    verify_only: bool
    i_understand_mainnet_costs: bool


def build_arg_parser() -> argparse.ArgumentParser:
    """Builds the migration driver's CLI argument parser.

    Returns:
        A configured `argparse.ArgumentParser`.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Migrate V1 on-chain state (AuthenSnap NFTs, Token/Glas virtual "
            "balances) to freshly deployed V2 contracts. Defaults to a "
            "plan-only dry run; see scripts/MIGRATION_RUNBOOK.md."
        )
    )
    parser.add_argument(
        "--source-rpc",
        default=None,
        help="Source-chain RPC URL. Default: $SEPOLIA_RPC_URL.",
    )
    parser.add_argument(
        "--source-nft",
        default=None,
        help="V1 AuthenSnap address. Default: $CONTRACT_ADDRESS.",
    )
    parser.add_argument(
        "--source-token",
        default=None,
        help="V1 Token address. Default: $TOKEN_CONTRACT_ADDRESS.",
    )
    parser.add_argument(
        "--source-glas",
        default=None,
        help="V1 Glas address. Default: $GLAS_CONTRACT_ADDRESS.",
    )
    parser.add_argument(
        "--target-rpc",
        required=True,
        help="Target-chain RPC URL. No default -- always a fresh deploy.",
    )
    parser.add_argument(
        "--target-nft",
        required=True,
        help="V2 AuthenSnap address. No default.",
    )
    parser.add_argument(
        "--target-token",
        required=True,
        help="V2 Token address. No default.",
    )
    parser.add_argument(
        "--target-glas",
        required=True,
        help="V2 Glas address. No default.",
    )
    parser.add_argument(
        "--target-key",
        default="PRIVATE_KEY",
        help=(
            "Name of the env var holding the TARGET chain's signing "
            "private key (default: PRIVATE_KEY). Use a different env var "
            "name for a mainnet cutover's dedicated key."
        ),
    )
    parser.add_argument(
        "--balances-from",
        choices=BALANCES_FROM_CHOICES,
        default="firestore",
        help=(
            "Source for TKN balances: 'firestore' (default, authoritative) "
            "or 'chain' (verify/fallback for users already found in "
            "Firestore -- not a replacement enumeration source). GLAS "
            "balances are always read from the V1 chain regardless of this "
            "flag (no Firestore mirror exists for GLAS)."
        ),
    )
    parser.add_argument(
        "--checkpoint",
        default=str(DEFAULT_CHECKPOINT_PATH),
        help=f"Checkpoint file path. Default: {DEFAULT_CHECKPOINT_PATH}.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Send real transactions on the target chain. Default: off.",
    )
    parser.add_argument(
        "--close-migration",
        action="store_true",
        help=(
            "Call closeMigration() on all three target contracts. Separate "
            "from --execute -- never implied by it. Only takes effect "
            "combined with --execute."
        ),
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Run phase 3 (verification) standalone; skip planning/execution.",
    )
    parser.add_argument(
        "--i-understand-mainnet-costs",
        action="store_true",
        help="Required, in addition to --execute, when target chainId == 1.",
    )
    return parser


def load_config(argv: list[str] | None = None) -> MigrationConfig:
    """Parses CLI args (with env var fallbacks) into a `MigrationConfig`.

    Loads `authensnap_server/.env` first (read-only) so the source-side
    defaults (`SEPOLIA_RPC_URL`, `CONTRACT_ADDRESS`,
    `TOKEN_CONTRACT_ADDRESS`, `GLAS_CONTRACT_ADDRESS`) and the named
    target-key env var are available -- exactly like `clear_leaderboard.py`
    / `server.py` already do. Never writes to `.env`.

    Args:
        argv: Argument list to parse (defaults to `sys.argv[1:]`).

    Returns:
        A fully resolved `MigrationConfig`.

    Raises:
        ConfigError: If a required value has no CLI value and no env
            fallback.
    """
    load_dotenv(dotenv_path=SERVER_ROOT / ".env")

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    source_rpc = args.source_rpc or os.getenv("SEPOLIA_RPC_URL")
    source_nft = args.source_nft or os.getenv("CONTRACT_ADDRESS")
    source_token = args.source_token or os.getenv("TOKEN_CONTRACT_ADDRESS")
    source_glas = args.source_glas or os.getenv("GLAS_CONTRACT_ADDRESS")

    missing = [
        name
        for name, value in (
            ("--source-rpc / SEPOLIA_RPC_URL", source_rpc),
            ("--source-nft / CONTRACT_ADDRESS", source_nft),
            ("--source-token / TOKEN_CONTRACT_ADDRESS", source_token),
            ("--source-glas / GLAS_CONTRACT_ADDRESS", source_glas),
        )
        if not value
    ]
    if missing and not args.verify_only:
        raise ConfigError(
            "Missing required source-chain config (no CLI flag and no env "
            f"fallback): {', '.join(missing)}."
        )

    target_private_key = os.getenv(args.target_key)
    if not args.verify_only and not target_private_key:
        raise ConfigError(
            f"Env var {args.target_key!r} (the signing key for the TARGET "
            "chain) is not set. Set it, or pass a different --target-key "
            "env-var name."
        )

    return MigrationConfig(
        source_rpc=source_rpc or "",
        source_nft=source_nft or "",
        source_token=source_token or "",
        source_glas=source_glas or "",
        target_rpc=args.target_rpc,
        target_nft=args.target_nft,
        target_token=args.target_token,
        target_glas=args.target_glas,
        target_key_env_name=args.target_key,
        target_private_key=target_private_key,
        balances_from=args.balances_from,
        checkpoint_path=Path(args.checkpoint),
        execute=args.execute,
        close_migration=args.close_migration,
        verify_only=args.verify_only,
        i_understand_mainnet_costs=args.i_understand_mainnet_costs,
    )
