"""Tests for migration_lib.cost_estimate -- arithmetic only, no live RPC."""

from migration_lib.cost_estimate import (
    CLOSE_MIGRATION_CALL_COUNT,
    GAS_PER_CREDIT_ENTRY,
    GAS_PER_NFT_ADDRESS,
    GAS_PER_NFT_VIRTUAL,
    GAS_PER_SETUP_CALL,
    SETUP_CALL_COUNT,
    estimate_cost,
    estimate_total_gas,
)
from web3 import Web3

from tests.conftest import FakeEth, FakeWeb3


def test_estimate_total_gas_breakdown_matches_expected_math():
    breakdown = estimate_total_gas(
        virtual_count=10, address_count=2, token_entry_count=5, glas_entry_count=3
    )

    expected_nft_gas = 10 * GAS_PER_NFT_VIRTUAL + 2 * GAS_PER_NFT_ADDRESS
    expected_token_gas = 5 * GAS_PER_CREDIT_ENTRY
    expected_glas_gas = 3 * GAS_PER_CREDIT_ENTRY
    expected_setup_gas = SETUP_CALL_COUNT * GAS_PER_SETUP_CALL
    expected_close_gas = CLOSE_MIGRATION_CALL_COUNT * GAS_PER_SETUP_CALL

    assert breakdown["nft_gas"] == expected_nft_gas
    assert breakdown["token_gas"] == expected_token_gas
    assert breakdown["glas_gas"] == expected_glas_gas
    assert breakdown["setup_gas"] == expected_setup_gas
    assert breakdown["close_migration_gas"] == expected_close_gas
    assert breakdown["total_gas"] == (
        expected_nft_gas + expected_token_gas + expected_glas_gas + expected_setup_gas
    )


def test_estimate_total_gas_zero_counts_is_just_setup_overhead():
    breakdown = estimate_total_gas(0, 0, 0, 0)
    assert breakdown["total_gas"] == SETUP_CALL_COUNT * GAS_PER_SETUP_CALL


def test_estimate_cost_eth_math_matches_gas_times_price(tmp_path):
    gas_price = Web3.to_wei(10, "gwei")
    fake_w3 = FakeWeb3(FakeEth(gas_price_wei=gas_price))
    signer_address = "0x00000000000000000000000000000000000001aB"
    fake_w3.eth.set_balance(signer_address, Web3.to_wei(100, "ether"))

    estimate = estimate_cost(
        fake_w3,
        virtual_count=1,
        address_count=0,
        token_entry_count=0,
        glas_entry_count=0,
        signer_address=signer_address,
    )

    expected_gas = SETUP_CALL_COUNT * GAS_PER_SETUP_CALL + GAS_PER_NFT_VIRTUAL
    expected_wei = expected_gas * gas_price
    assert estimate.total_gas == expected_gas
    assert estimate.total_wei == expected_wei
    assert estimate.total_eth == float(Web3.from_wei(expected_wei, "ether"))
    assert estimate.target_gas_price_wei == gas_price


def test_estimate_cost_sufficient_when_balance_covers_margin():
    fake_w3 = FakeWeb3(FakeEth(gas_price_wei=Web3.to_wei(1, "gwei")))
    signer_address = "0x00000000000000000000000000000000000001aB"
    # Plenty of ETH -- should be comfortably sufficient.
    fake_w3.eth.set_balance(signer_address, Web3.to_wei(1000, "ether"))

    estimate = estimate_cost(
        fake_w3,
        virtual_count=5,
        address_count=0,
        token_entry_count=0,
        glas_entry_count=0,
        signer_address=signer_address,
    )

    assert estimate.sufficient is True


def test_estimate_cost_insufficient_when_balance_too_low():
    fake_w3 = FakeWeb3(FakeEth(gas_price_wei=Web3.to_wei(100, "gwei")))
    signer_address = "0x00000000000000000000000000000000000001aB"
    fake_w3.eth.set_balance(signer_address, 1)  # effectively nothing

    estimate = estimate_cost(
        fake_w3,
        virtual_count=496,
        address_count=0,
        token_entry_count=0,
        glas_entry_count=0,
        signer_address=signer_address,
    )

    assert estimate.sufficient is False


def test_estimate_cost_applies_safety_margin():
    gas_price = Web3.to_wei(1, "gwei")
    fake_w3 = FakeWeb3(FakeEth(gas_price_wei=gas_price))
    signer_address = "0x00000000000000000000000000000000000001aB"

    breakdown = estimate_total_gas(1, 0, 0, 0)
    exact_wei = breakdown["total_gas"] * gas_price
    # Fund EXACTLY the raw cost, with nothing left for the safety margin.
    fake_w3.eth.set_balance(signer_address, exact_wei)

    estimate = estimate_cost(
        fake_w3,
        virtual_count=1,
        address_count=0,
        token_entry_count=0,
        glas_entry_count=0,
        signer_address=signer_address,
        safety_margin=1.2,
    )

    assert estimate.sufficient is False
