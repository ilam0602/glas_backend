"""Gas/ETH cost estimation for the migration plan.

All gas-per-operation constants are PLANNING APPROXIMATIONS sourced from
the measured benchmarks in `authensnap_sc/docs/MIGRATION-V2.md` and
`token_sc/docs/MIGRATION-V2.md` -- see each constant's comment for its
source. Both docs are explicit that these are "planning numbers, not a
quote -- always re-estimate gas and re-check the current base fee
immediately before running the real migration" (see
`scripts/MIGRATION_RUNBOOK.md`). This module does pull a LIVE `eth_gasPrice`
from the target RPC during planning for exactly that reason -- it's the one
read-only call the task brief explicitly allows outside of tests, since
reading a price quote cannot write any state.
"""

from dataclasses import dataclass

# authensnap_sc/docs/MIGRATION-V2.md: migrateMintToVirtualBatch at the
# 40-entry max batch size, amortized gas/token (conservative -- the
# overwhelming majority of V1 tokens are in virtual custody per that doc).
GAS_PER_NFT_VIRTUAL = 210_638

# Same table, migrateMintToAddressBatch at the 40-entry max batch size.
GAS_PER_NFT_ADDRESS = 143_702

# token_sc/docs/MIGRATION-V2.md: migrateBatchCredit at the 500-entry max
# batch size, amortized gas/user. Token and Glas converge to roughly
# 25,100-25,200 gas/user; this uses the (very slightly) higher, more
# conservative Token figure for both contracts.
GAS_PER_CREDIT_ENTRY = 25_200

# Not separately benchmarked in either MIGRATION-V2.md doc -- a conservative
# planning placeholder for the small one-off owner calls this script makes
# (setLegacySource x3, closeMigration x3, Glas.setPrice, Glas.mintToPool).
# Real cost is almost certainly lower; this only pads the estimate upward,
# never shrinks it.
GAS_PER_SETUP_CALL = 60_000

# setLegacySource x3 + Glas.setPrice + Glas.mintToPool. closeMigration (x3)
# is costed separately below since it's a distinct, later, explicit step
# (--close-migration), not part of the main batch-execution estimate.
SETUP_CALL_COUNT = 5
CLOSE_MIGRATION_CALL_COUNT = 3

# Multiplier applied to the raw estimated cost before comparing against the
# target signer's balance -- pads for base-fee drift between planning time
# and actual execution time (both docs stress re-quoting gas immediately
# before a real run; this margin is a planning safety net, not a substitute
# for that).
DEFAULT_SAFETY_MARGIN = 1.2


@dataclass(frozen=True)
class CostEstimate:
    """Estimated gas/ETH cost for executing the full migration plan.

    Attributes:
        target_gas_price_wei: Live `eth_gasPrice` read from the target RPC.
        nft_gas: Estimated gas for all NFT migration batches.
        token_gas: Estimated gas for all TKN credit batches.
        glas_gas: Estimated gas for all GLAS credit batches.
        setup_gas: Estimated gas for the one-off setup calls (not
            including `closeMigration`).
        close_migration_gas: Estimated gas for the three `closeMigration`
            calls, costed separately (a later, explicit step).
        total_gas: Sum of nft_gas + token_gas + glas_gas + setup_gas
            (excludes close_migration_gas -- see its own field).
        total_wei: `total_gas * target_gas_price_wei`.
        total_eth: `total_wei` in ETH.
        signer_address: The target-chain signer's address.
        signer_balance_wei: The target-chain signer's current ETH balance.
        signer_balance_eth: `signer_balance_wei` in ETH.
        sufficient: Whether `signer_balance_wei` covers `total_wei *
            DEFAULT_SAFETY_MARGIN`.
    """

    target_gas_price_wei: int
    nft_gas: int
    token_gas: int
    glas_gas: int
    setup_gas: int
    close_migration_gas: int
    total_gas: int
    total_wei: int
    total_eth: float
    signer_address: str
    signer_balance_wei: int
    signer_balance_eth: float
    sufficient: bool


def estimate_total_gas(
    virtual_count: int,
    address_count: int,
    token_entry_count: int,
    glas_entry_count: int,
) -> dict[str, int]:
    """Computes the raw gas-unit breakdown for the migration plan.

    Args:
        virtual_count: Number of virtual-custody NFTs to migrate.
        address_count: Number of externally-held NFTs to migrate.
        token_entry_count: Number of TKN credit-batch entries.
        glas_entry_count: Number of GLAS credit-batch entries.

    Returns:
        A dict with keys "nft_gas", "token_gas", "glas_gas", "setup_gas",
        "close_migration_gas", "total_gas".
    """
    nft_gas = virtual_count * GAS_PER_NFT_VIRTUAL + address_count * GAS_PER_NFT_ADDRESS
    token_gas = token_entry_count * GAS_PER_CREDIT_ENTRY
    glas_gas = glas_entry_count * GAS_PER_CREDIT_ENTRY
    setup_gas = SETUP_CALL_COUNT * GAS_PER_SETUP_CALL
    close_migration_gas = CLOSE_MIGRATION_CALL_COUNT * GAS_PER_SETUP_CALL
    total_gas = nft_gas + token_gas + glas_gas + setup_gas
    return {
        "nft_gas": nft_gas,
        "token_gas": token_gas,
        "glas_gas": glas_gas,
        "setup_gas": setup_gas,
        "close_migration_gas": close_migration_gas,
        "total_gas": total_gas,
    }


def estimate_cost(
    target_w3,
    virtual_count: int,
    address_count: int,
    token_entry_count: int,
    glas_entry_count: int,
    signer_address: str,
    safety_margin: float = DEFAULT_SAFETY_MARGIN,
) -> CostEstimate:
    """Builds a full `CostEstimate` for the migration plan.

    Args:
        target_w3: A Web3 instance connected to the TARGET chain.
        virtual_count: Number of virtual-custody NFTs to migrate.
        address_count: Number of externally-held NFTs to migrate.
        token_entry_count: Number of TKN credit-batch entries.
        glas_entry_count: Number of GLAS credit-batch entries.
        signer_address: The target-chain signer's checksum address.
        safety_margin: Multiplier applied before the sufficiency check.

    Returns:
        A populated `CostEstimate`.
    """
    gas_breakdown = estimate_total_gas(
        virtual_count, address_count, token_entry_count, glas_entry_count
    )
    gas_price_wei = target_w3.eth.gas_price
    total_gas = gas_breakdown["total_gas"]
    total_wei = total_gas * gas_price_wei
    total_eth = float(target_w3.from_wei(total_wei, "ether"))

    signer_balance_wei = target_w3.eth.get_balance(signer_address)
    signer_balance_eth = float(target_w3.from_wei(signer_balance_wei, "ether"))
    sufficient = signer_balance_wei >= int(total_wei * safety_margin)

    return CostEstimate(
        target_gas_price_wei=gas_price_wei,
        nft_gas=gas_breakdown["nft_gas"],
        token_gas=gas_breakdown["token_gas"],
        glas_gas=gas_breakdown["glas_gas"],
        setup_gas=gas_breakdown["setup_gas"],
        close_migration_gas=gas_breakdown["close_migration_gas"],
        total_gas=total_gas,
        total_wei=total_wei,
        total_eth=total_eth,
        signer_address=signer_address,
        signer_balance_wei=signer_balance_wei,
        signer_balance_eth=signer_balance_eth,
        sufficient=sufficient,
    )


def cost_estimate_to_dict(estimate: CostEstimate) -> dict:
    """Serializes a `CostEstimate` to a JSON-able dict."""
    return dict(estimate.__dict__)
