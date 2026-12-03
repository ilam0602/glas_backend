"""Phase 3 (VERIFY) of the migration driver.

Always runs after a real `--execute`; also runnable standalone via
`--verify-only` against already-migrated target contracts. Every check is
read-only.
"""

from dataclasses import dataclass
from typing import Any

from web3 import Web3
from web3.contract import Contract

from migration_lib.planning import MigrationPlan, NftRecord

# "N random tokens" per the task brief -- implemented as an evenly-spaced
# deterministic sample (first/last/evenly-spread through the middle)
# rather than a random one, so a verification run is reproducible.
NFT_SPOT_CHECK_SAMPLE_SIZE = 10

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


@dataclass(frozen=True)
class CheckResult:
    """One pass/fail line of the verification report.

    Attributes:
        name: Short identifier for the check.
        passed: Whether the check passed.
        detail: Human-readable detail (expected vs. actual, etc).
    """

    name: str
    passed: bool
    detail: str


def _even_sample(items: list[Any], sample_size: int) -> list[Any]:
    """Picks an evenly-spaced, deterministic sample of up to `sample_size`.

    Args:
        items: The population to sample from.
        sample_size: Maximum number of items to return.

    Returns:
        Up to `sample_size` items, evenly spread across `items`'s order.
        Returns all of `items` if it's already that small or smaller.
    """
    if len(items) <= sample_size:
        return list(items)
    step = len(items) / sample_size
    return [items[int(i * step)] for i in range(sample_size)]


def verify_nft_supply(nft_contract: Contract, expected_total: int) -> CheckResult:
    """Checks the V2 AuthenSnap `totalSupply()` matches the plan's count."""
    actual = nft_contract.functions.totalSupply().call()
    return CheckResult(
        "nft_total_supply",
        actual == expected_total,
        f"expected {expected_total}, got {actual}",
    )


def verify_one_nft_record(nft_contract: Contract, record: NftRecord) -> CheckResult:
    """Spot-checks one migrated token's owner/virtualOwner and tokenURI."""
    owner = Web3.to_checksum_address(
        nft_contract.functions.ownerOf(record.token_id).call()
    )
    uri = nft_contract.functions.tokenURI(record.token_id).call()
    uri_ok = uri == record.image_link

    if record.kind == "virtual":
        virtual_owner = bytes(
            nft_contract.functions.getVirtualOwner(record.token_id).call()
        )
        expected_hash = Web3.to_bytes(hexstr=record.user_id_hash)
        custody_ok = owner == Web3.to_checksum_address(nft_contract.address)
        ok = custody_ok and virtual_owner == expected_hash and uri_ok
        detail = f"kind=virtual custody_ok={custody_ok} hash_ok={virtual_owner == expected_hash} uri_ok={uri_ok}"
    else:
        recipient = Web3.to_checksum_address(record.recipient)
        ok = owner == recipient and uri_ok
        detail = f"kind=address owner_ok={owner == recipient} uri_ok={uri_ok}"

    return CheckResult(f"nft_token_{record.token_id}", ok, detail)


def verify_nft_spot_check(
    nft_contract: Contract,
    nft_records: list[NftRecord],
    sample_size: int = NFT_SPOT_CHECK_SAMPLE_SIZE,
) -> list[CheckResult]:
    """Spot-checks a deterministic sample of migrated NFTs."""
    sample = _even_sample(nft_records, sample_size)
    return [verify_one_nft_record(nft_contract, record) for record in sample]


def verify_one_post_provenance(
    firestore_db: Any,
    record: NftRecord,
    target_contract_address: str,
    target_chain_id: int,
    source_contract_address: str,
    source_chain_id: int,
) -> "CheckResult | None":
    """Spot-checks one migrated token's `posts/{tokenId}` provenance fields.

    Returns None (not a failure) when there's no `posts/{tokenId}` doc at
    all -- expected for an "address"-kind (externally-held) V1 token that
    was never saved as an app post, see `migration_lib.post_provenance`.

    Args:
        firestore_db: A Firestore client (real or fake); read-only here.
        record: The `NftRecord` to spot-check.
        target_contract_address: The V2 AuthenSnap address tokens now live
            on.
        target_chain_id: The V2 target chain id.
        source_contract_address: The V1 AuthenSnap address tokens migrated
            from.
        source_chain_id: The V1 source chain id.

    Returns:
        A `CheckResult`, or None if the token has no post doc.
    """
    doc = firestore_db.collection("posts").document(str(record.token_id)).get()
    if not doc.exists:
        return None

    data = doc.to_dict() or {}
    target_checksum = Web3.to_checksum_address(target_contract_address)
    source_checksum = Web3.to_checksum_address(source_contract_address)
    ok = (
        data.get("contractAddress") == target_checksum
        and data.get("chainId") == target_chain_id
        and data.get("legacy") is True
        and data.get("legacyContract") == source_checksum
        and data.get("legacyChainId") == source_chain_id
    )
    return CheckResult(
        f"post_provenance_{record.token_id}",
        ok,
        f"contractAddress={data.get('contractAddress')!r} "
        f"chainId={data.get('chainId')!r} legacy={data.get('legacy')!r} "
        f"legacyContract={data.get('legacyContract')!r} "
        f"legacyChainId={data.get('legacyChainId')!r}",
    )


def verify_post_provenance_spot_check(
    firestore_db: Any,
    nft_records: list[NftRecord],
    target_contract_address: str,
    target_chain_id: int,
    source_contract_address: str,
    source_chain_id: int,
    sample_size: int = NFT_SPOT_CHECK_SAMPLE_SIZE,
) -> list[CheckResult]:
    """Spot-checks `posts/{tokenId}` provenance for a deterministic sample
    of migrated NFTs. Tokens with no post doc are silently excluded from the
    results (not failed) -- see `verify_one_post_provenance`.
    """
    sample = _even_sample(nft_records, sample_size)
    results = []
    for record in sample:
        result = verify_one_post_provenance(
            firestore_db,
            record,
            target_contract_address,
            target_chain_id,
            source_contract_address,
            source_chain_id,
        )
        if result is not None:
            results.append(result)
    return results


def verify_credit_total(
    contract: Contract, expected_total_wei: int, label: str
) -> CheckResult:
    """Checks a V2 contract's `totalVirtualBalance()` matches the plan."""
    actual = contract.functions.totalVirtualBalance().call()
    return CheckResult(
        f"{label}_total_virtual_balance",
        actual == expected_total_wei,
        f"expected {expected_total_wei}, got {actual}",
    )


def verify_glas_solvency(glas_contract: Contract) -> CheckResult:
    """Checks the Glas solvency invariant: pool backing >= virtual balance."""
    pool = glas_contract.functions.getPoolBalance().call()
    total_virtual = glas_contract.functions.totalVirtualBalance().call()
    return CheckResult(
        "glas_solvency_invariant",
        pool >= total_virtual,
        f"pool={pool} totalVirtualBalance={total_virtual}",
    )


def verify_glas_price(glas_contract: Contract, expected_price_wei: int) -> CheckResult:
    """Checks the V2 Glas price matches the V1 price carried over."""
    actual = glas_contract.functions.glasPriceUsd().call()
    return CheckResult(
        "glas_price",
        actual == expected_price_wei,
        f"expected {expected_price_wei}, got {actual}",
    )


def run_verification(
    plan: MigrationPlan,
    target_nft: Contract,
    target_token: Contract,
    target_glas: Contract,
    *,
    firestore_db: Any = None,
    target_chain_id: int | None = None,
) -> list[CheckResult]:
    """Runs every Phase 3 check against the target contracts.

    Args:
        plan: The `MigrationPlan` to verify against.
        target_nft: Bound V2 AuthenSnap contract.
        target_token: Bound V2 Token contract.
        target_glas: Bound V2 Glas contract.
        firestore_db: A Firestore client (real or fake). When given (along
            with `target_chain_id`), also spot-checks `posts/{tokenId}`
            migration provenance (see `verify_post_provenance_spot_check`).
            Skipped entirely when None.
        target_chain_id: The V2 target chain id. Required when
            `firestore_db` is given.

    Returns:
        A list of `CheckResult`, one per check (NFT spot-checks, and post
        provenance spot-checks when enabled, each contribute one per
        sampled token).
    """
    results = [verify_nft_supply(target_nft, len(plan.nft_records))]
    results.extend(verify_nft_spot_check(target_nft, plan.nft_records))
    results.append(verify_credit_total(target_token, plan.token_total_wei, "token"))
    results.append(verify_credit_total(target_glas, plan.glas_total_wei, "glas"))
    results.append(verify_glas_solvency(target_glas))
    results.append(verify_glas_price(target_glas, plan.glas_v1_price_usd_wei))
    if firestore_db is not None:
        results.extend(
            verify_post_provenance_spot_check(
                firestore_db,
                plan.nft_records,
                plan.target_nft,
                target_chain_id,
                plan.source_nft,
                plan.source_chain_id,
            )
        )
    return results


def report(results: list[CheckResult]) -> bool:
    """Prints a pass/fail report to stdout.

    Args:
        results: The checks to report.

    Returns:
        True iff every check passed.
    """
    all_passed = True
    print("\n=== Verification report ===")
    for result in results:
        status = "PASS" if result.passed else "FAIL"
        if not result.passed:
            all_passed = False
        print(f"[{status}] {result.name}: {result.detail}")
    print(f"Overall: {'PASS' if all_passed else 'FAIL'}")
    print("============================\n")
    return all_passed
