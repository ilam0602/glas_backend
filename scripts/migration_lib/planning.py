"""Phase 1 (PLAN) of the migration driver -- always runs.

Enumerates V1 on-chain NFT state and Token/Glas balances, and assembles a
`MigrationPlan` that phases 2 (execute) and 3 (verify) both consume.

Balance sourcing deliberately differs between TKN and GLAS, and this is a
DELIBERATE DEVIATION from the task brief in favor of the authoritative
`token_sc/docs/MIGRATION-V2.md`, per the standing instruction that the docs
win on any contradiction:

- TKN: `tokenBalances.earnedBalance` in Firestore is the authoritative,
  on-chain-eligible ledger (same bucket `server.py`'s `/sync-token-balance`
  treats as authoritative). `--balances-from chain` reads the V1 Token
  contract's `getVirtualBalance` instead, as a verify/fallback mode, for
  users already found in Firestore.
- GLAS: there is NO Firestore mirror for GLAS virtual balances at all (see
  MIGRATION-V2.md's "Migrating existing on-chain virtual balances" section
  -- GLAS balances credited via `creditFromPool` are V1-only state). GLAS
  entries are therefore ALWAYS read from the V1 Glas contract's
  `getVirtualBalance`, regardless of `--balances-from`.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from web3 import Web3
from web3.contract import Contract

from migration_lib.hashing import compute_user_id_hash, platform_wallet_hash


@dataclass(frozen=True)
class NftRecord:
    """One V1 AuthenSnap token to be replayed onto V2.

    Attributes:
        token_id: The token's original (and to-be-preserved) tokenId.
        kind: "virtual" (held in V1 custody) or "address" (exported to a
            real wallet on V1).
        user_id_hash: Hex-encoded bytes32 userIdHash, present iff
            kind == "virtual".
        recipient: Checksum address, present iff kind == "address".
        image_link: The V1 `tokenURI` value to carry over unchanged.
    """

    token_id: int
    kind: str
    user_id_hash: str | None
    recipient: str | None
    image_link: str


@dataclass(frozen=True)
class CreditEntry:
    """One `(userIdHash, amount)` pair for a TKN or GLAS credit batch.

    Attributes:
        user_id: The off-chain user id, or the sentinel "__PLATFORM__" for
            the reserved platform bucket (TKN only).
        user_id_hash: Hex-encoded bytes32 userIdHash.
        amount_wei: Amount to credit, in wei (18-decimal ERC20 units).
    """

    user_id: str
    user_id_hash: str
    amount_wei: int


PLATFORM_SENTINEL_USER_ID = "__PLATFORM__"


@dataclass
class MigrationPlan:
    """The full output of Phase 1, consumed by phases 2 and 3.

    Attributes:
        source_nft, source_token, source_glas: V1 contract addresses.
        target_nft, target_token, target_glas: V2 contract addresses.
        source_chain_id: Chain id the V1 contracts live on (recorded via
            `setLegacySource` on every V2 contract).
        nft_records: Every V1 token, classified virtual vs. address.
        token_entries: TKN credit-batch entries (including the platform
            bucket).
        glas_entries: GLAS credit-batch entries.
        glas_v1_price_usd_wei: V1 Glas's `glasPriceUsd`, carried over via
            `setPrice` on V2.
        glas_v1_pool_balance_wei: V1 Glas's pool `balanceOf(contract)`,
            recorded for the human-readable summary only (not itself
            migrated -- V2's pool is funded fresh via `mintToPool`).
        cost_estimate: Populated after `cost_estimate.estimate_cost` runs;
            None until then.
    """

    source_nft: str
    source_token: str
    source_glas: str
    target_nft: str
    target_token: str
    target_glas: str
    source_chain_id: int
    nft_records: list[NftRecord] = field(default_factory=list)
    token_entries: list[CreditEntry] = field(default_factory=list)
    glas_entries: list[CreditEntry] = field(default_factory=list)
    glas_v1_price_usd_wei: int = 0
    glas_v1_pool_balance_wei: int = 0
    cost_estimate: dict[str, Any] | None = None

    @property
    def virtual_nft_records(self) -> list[NftRecord]:
        """NFT records that belong in a `migrateMintToVirtualBatch` call."""
        return [r for r in self.nft_records if r.kind == "virtual"]

    @property
    def address_nft_records(self) -> list[NftRecord]:
        """NFT records that belong in a `migrateMintToAddressBatch` call."""
        return [r for r in self.nft_records if r.kind == "address"]

    @property
    def token_total_wei(self) -> int:
        """Sum of every TKN credit entry, including the platform bucket."""
        return sum(e.amount_wei for e in self.token_entries)

    @property
    def glas_total_wei(self) -> int:
        """Sum of every GLAS credit entry."""
        return sum(e.amount_wei for e in self.glas_entries)


def enumerate_v1_nfts(source_nft_contract: Contract, source_nft_address: str) -> list[NftRecord]:
    """Walks the V1 AuthenSnap contract and classifies every token.

    Uses `totalSupply()`/`tokenByIndex()` (ERC721Enumerable) to walk every
    token, then `ownerOf()` to tell virtual custody (owner == the V1
    contract itself) from an externally-held token.

    Args:
        source_nft_contract: Bound V1 AuthenSnap contract (read-only).
        source_nft_address: The V1 contract's own address, used to detect
            virtual custody.

    Returns:
        One `NftRecord` per V1 token, in `tokenByIndex` order.
    """
    custody_address = Web3.to_checksum_address(source_nft_address)
    total_supply = source_nft_contract.functions.totalSupply().call()

    records: list[NftRecord] = []
    for index in range(total_supply):
        token_id = source_nft_contract.functions.tokenByIndex(index).call()
        owner = Web3.to_checksum_address(
            source_nft_contract.functions.ownerOf(token_id).call()
        )
        image_link = source_nft_contract.functions.tokenURI(token_id).call()

        if owner == custody_address:
            user_id_hash = source_nft_contract.functions.getVirtualOwner(
                token_id
            ).call()
            records.append(
                NftRecord(
                    token_id=token_id,
                    kind="virtual",
                    user_id_hash=bytes(user_id_hash).hex(),
                    recipient=None,
                    image_link=image_link,
                )
            )
        else:
            records.append(
                NftRecord(
                    token_id=token_id,
                    kind="address",
                    user_id_hash=None,
                    recipient=owner,
                    image_link=image_link,
                )
            )
    return records


def build_token_entries(
    user_ids: list[str],
    firestore_db: Any,
    source_token_contract: Contract,
    balances_from: str,
) -> list[CreditEntry]:
    """Builds TKN credit-batch entries (one per known user, plus platform).

    Args:
        user_ids: Known userIds (from `firestore_source.enumerate_known_user_ids`).
        firestore_db: Firestore client, used when `balances_from == "firestore"`.
        source_token_contract: Bound V1 Token contract (read-only), used
            for the platform-bucket balance always, and for per-user
            balances when `balances_from == "chain"`.
        balances_from: "firestore" (authoritative) or "chain"
            (verify/fallback for these same users -- not an enumeration
            source; see this module's docstring).

    Returns:
        A list of non-zero-amount `CreditEntry` objects.
    """
    # Local import to avoid a hard dependency from planning.py on
    # firestore_source.py's module being importable in every test context.
    from migration_lib.firestore_source import read_earned_balance

    entries: list[CreditEntry] = []
    for user_id in user_ids:
        user_id_hash = compute_user_id_hash(user_id)
        if balances_from == "firestore":
            earned = read_earned_balance(firestore_db, user_id)
            amount_wei = int(Web3.to_wei(earned, "ether"))
        else:
            amount_wei = int(
                source_token_contract.functions.getVirtualBalance(
                    user_id_hash
                ).call()
            )
        if amount_wei:
            entries.append(CreditEntry(user_id, user_id_hash.hex(), amount_wei))

    platform_balance_wei = int(
        source_token_contract.functions.getPlatformBalance().call()
    )
    if platform_balance_wei:
        entries.append(
            CreditEntry(
                PLATFORM_SENTINEL_USER_ID,
                platform_wallet_hash().hex(),
                platform_balance_wei,
            )
        )
    return entries


def build_glas_entries(
    user_ids: list[str], source_glas_contract: Contract
) -> list[CreditEntry]:
    """Builds GLAS credit-batch entries, always read from V1 on-chain.

    Unlike TKN, GLAS virtual balances have no Firestore mirror (see this
    module's docstring) -- `--balances-from` does not govern this function.

    Args:
        user_ids: Known userIds (from
            `firestore_source.enumerate_known_user_ids` -- Firestore is
            still the source of *which users to check*, just not of their
            GLAS *amounts*).
        source_glas_contract: Bound V1 Glas contract (read-only).

    Returns:
        A list of non-zero-amount `CreditEntry` objects.
    """
    entries: list[CreditEntry] = []
    for user_id in user_ids:
        user_id_hash = compute_user_id_hash(user_id)
        amount_wei = int(
            source_glas_contract.functions.getVirtualBalance(user_id_hash).call()
        )
        if amount_wei:
            entries.append(CreditEntry(user_id, user_id_hash.hex(), amount_wei))
    return entries


def chunk_list(items: list[Any], size: int) -> list[list[Any]]:
    """Splits `items` into consecutive chunks of at most `size` entries.

    Args:
        items: The list to chunk.
        size: Maximum chunk size.

    Returns:
        A list of chunks, preserving order. Empty if `items` is empty.
    """
    return [items[i : i + size] for i in range(0, len(items), size)]


def plan_to_dict(plan: MigrationPlan) -> dict[str, Any]:
    """Serializes a `MigrationPlan` to a JSON-able dict."""
    return {
        "source_nft": plan.source_nft,
        "source_token": plan.source_token,
        "source_glas": plan.source_glas,
        "target_nft": plan.target_nft,
        "target_token": plan.target_token,
        "target_glas": plan.target_glas,
        "source_chain_id": plan.source_chain_id,
        "nft_records": [vars(r) for r in plan.nft_records],
        "token_entries": [vars(e) for e in plan.token_entries],
        "glas_entries": [vars(e) for e in plan.glas_entries],
        "glas_v1_price_usd_wei": plan.glas_v1_price_usd_wei,
        "glas_v1_pool_balance_wei": plan.glas_v1_pool_balance_wei,
        "cost_estimate": plan.cost_estimate,
    }


def plan_from_dict(data: dict[str, Any]) -> MigrationPlan:
    """Deserializes a `MigrationPlan` previously written by `save_plan`."""
    return MigrationPlan(
        source_nft=data["source_nft"],
        source_token=data["source_token"],
        source_glas=data["source_glas"],
        target_nft=data["target_nft"],
        target_token=data["target_token"],
        target_glas=data["target_glas"],
        source_chain_id=data["source_chain_id"],
        nft_records=[NftRecord(**r) for r in data["nft_records"]],
        token_entries=[CreditEntry(**e) for e in data["token_entries"]],
        glas_entries=[CreditEntry(**e) for e in data["glas_entries"]],
        glas_v1_price_usd_wei=data["glas_v1_price_usd_wei"],
        glas_v1_pool_balance_wei=data["glas_v1_pool_balance_wei"],
        cost_estimate=data.get("cost_estimate"),
    )


def save_plan(plan: MigrationPlan, path: Path) -> None:
    """Writes the plan to `path` as JSON (machine-consumable checkpoint input)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        json.dump(plan_to_dict(plan), handle, indent=2, sort_keys=True)


def load_plan(path: Path) -> MigrationPlan:
    """Loads a previously-saved plan (used by `--verify-only`).

    Args:
        path: Plan file path.

    Returns:
        The deserialized `MigrationPlan`.

    Raises:
        FileNotFoundError: If no plan has been saved at `path` yet.
    """
    with path.open("r") as handle:
        return plan_from_dict(json.load(handle))


def plan_output_path(checkpoint_path: Path) -> Path:
    """Derives the plan-JSON sibling path for a given checkpoint path."""
    return checkpoint_path.parent / "migration_plan.json"


def print_plan_summary(plan: MigrationPlan) -> None:
    """Prints the human-readable Phase 1 summary to stdout."""
    virtual_count = len(plan.virtual_nft_records)
    address_count = len(plan.address_nft_records)
    nft_virtual_batches = len(chunk_list(plan.virtual_nft_records, 40))
    nft_address_batches = len(chunk_list(plan.address_nft_records, 40))
    token_batches = len(chunk_list(plan.token_entries, 500))
    glas_batches = len(chunk_list(plan.glas_entries, 500))

    print("\n=== Migration plan summary ===")
    print(f"Source chain id      : {plan.source_chain_id}")
    print(f"NFTs (virtual)       : {virtual_count} ({nft_virtual_batches} batch(es) of <=40)")
    print(f"NFTs (address)       : {address_count} ({nft_address_batches} batch(es) of <=40)")
    print(
        f"TKN entries          : {len(plan.token_entries)} "
        f"({token_batches} batch(es) of <=500), total "
        f"{Web3.from_wei(plan.token_total_wei, 'ether')} TKN"
    )
    print(
        f"GLAS entries         : {len(plan.glas_entries)} "
        f"({glas_batches} batch(es) of <=500), total "
        f"{Web3.from_wei(plan.glas_total_wei, 'ether')} GLAS"
    )
    print(
        f"V1 Glas price (USD)  : {Web3.from_wei(plan.glas_v1_price_usd_wei, 'ether')}"
    )
    print(
        f"V1 Glas pool balance : "
        f"{Web3.from_wei(plan.glas_v1_pool_balance_wei, 'ether')} GLAS"
    )
    if plan.cost_estimate:
        est = plan.cost_estimate
        print(
            f"Estimated gas        : {est['total_gas']:,} gas @ "
            f"{Web3.from_wei(est['target_gas_price_wei'], 'gwei')} gwei "
            f"= {est['total_eth']:.5f} ETH"
        )
        print(
            f"Target signer        : {est['signer_address']} has "
            f"{est['signer_balance_eth']:.5f} ETH "
            f"({'SUFFICIENT' if est['sufficient'] else 'INSUFFICIENT'})"
        )
    print("================================\n")
