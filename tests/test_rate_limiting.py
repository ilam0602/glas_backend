"""Tests for rate_limiting.py (GAS_ABUSE_AUDIT-2026-11-25 fix E): the per-uid
daily/burst action counters, the toggle-privacy cooldown, and the global
on-chain circuit breaker (daily ETH budget, gas-price pause, low-balance
halts) -- plus the server.py wiring in send_contract_transaction (Fix D) and
/mint/async (the combined mint-action counter, Fix E.1).

Never touches a real chain or a real Firestore project: all web3/Firestore
objects are fakes (see fakes_common.py conventions).
"""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from web3 import Web3

import rate_limiting
import server
from fakes_common import FakeFirestoreDb, fake_transactional

# ---------------------------------------------------------------------------
# Per-uid daily / burst action counters (pure module-level tests)
# ---------------------------------------------------------------------------


def test_daily_cap_blocks_the_call_after_the_cap(monkeypatch):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINTS_PER_DAY", 3)
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINT_BURST_PER_MIN", 100)
    db = FakeFirestoreDb()
    for _ in range(3):
        rate_limiting.check_mint_limit(db, fake_transactional_module(), "u1")

    with pytest.raises(rate_limiting.RateLimitExceeded) as exc_info:
        rate_limiting.check_mint_limit(db, fake_transactional_module(), "u1")
    assert exc_info.value.retry_after is not None


def test_burst_cap_blocks_within_the_same_minute(monkeypatch):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINTS_PER_DAY", 100)
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINT_BURST_PER_MIN", 2)
    db = FakeFirestoreDb()
    for _ in range(2):
        rate_limiting.check_mint_limit(db, fake_transactional_module(), "u1")

    with pytest.raises(rate_limiting.RateLimitExceeded):
        rate_limiting.check_mint_limit(db, fake_transactional_module(), "u1")


def test_counters_are_isolated_per_uid(monkeypatch):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINTS_PER_DAY", 1)
    db = FakeFirestoreDb()
    rate_limiting.check_mint_limit(db, fake_transactional_module(), "u1")
    # u2's counter is independent -- must not inherit u1's exhausted cap.
    rate_limiting.check_mint_limit(db, fake_transactional_module(), "u2")


def test_token_tx_actions_are_counted_separately(monkeypatch):
    """export/import/transfer_post/burn each get their OWN 10/day counter,
    not a shared one -- exhausting "export" must not block "burn"."""
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_TOKEN_TX_PER_DAY", 1)
    db = FakeFirestoreDb()
    rate_limiting.check_token_tx_limit(db, fake_transactional_module(), "u1", "export")
    with pytest.raises(rate_limiting.RateLimitExceeded):
        rate_limiting.check_token_tx_limit(db, fake_transactional_module(), "u1", "export")
    # A different action for the same uid is unaffected.
    rate_limiting.check_token_tx_limit(db, fake_transactional_module(), "u1", "burn")


def test_fails_open_when_firestore_db_is_none(monkeypatch, caplog):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINTS_PER_DAY", 0)
    # Even with a cap of 0, a None firestore_db must not block -- it logs and
    # returns instead of ever reading/writing anything.
    rate_limiting.check_mint_limit(None, fake_transactional_module(), "u1")


def test_enforce_toggle_max_posts(monkeypatch):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_TOGGLE_MAX_POSTS", 5)
    rate_limiting.enforce_toggle_max_posts(5)  # exactly the cap: allowed
    with pytest.raises(rate_limiting.RateLimitExceeded):
        rate_limiting.enforce_toggle_max_posts(6)


def test_toggle_rate_limit_daily_cap_and_cooldown(monkeypatch):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_TOGGLE_PER_DAY", 1)
    db = FakeFirestoreDb()
    rate_limiting.check_toggle_rate_limit(db, fake_transactional_module(), "u1")
    # 2nd call same day: blocked by the cooldown (checked first), not just
    # the daily cap -- either way it must raise.
    with pytest.raises(rate_limiting.RateLimitExceeded):
        rate_limiting.check_toggle_rate_limit(db, fake_transactional_module(), "u1")


def test_toggle_rate_limit_cooldown_zeroed_falls_through_to_daily_cap(monkeypatch):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_TOGGLE_PER_DAY", 1)
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_TOGGLE_COOLDOWN_SECONDS", 0)
    db = FakeFirestoreDb()
    rate_limiting.check_toggle_rate_limit(db, fake_transactional_module(), "u1")
    with pytest.raises(rate_limiting.RateLimitExceeded) as exc_info:
        rate_limiting.check_toggle_rate_limit(db, fake_transactional_module(), "u1")
    assert "Daily limit" in str(exc_info.value)


def fake_transactional_module():
    """A stand-in for firebase_admin.firestore (the `fb_firestore` module
    arg) exposing just `.transactional`, matching the convention already
    used across server.py's test suite (SimpleNamespace(transactional=...))."""
    return SimpleNamespace(transactional=fake_transactional)


# ---------------------------------------------------------------------------
# Global circuit breaker: daily ETH budget / gas-price pause / low balance
# (pure module-level tests, no server.py involved)
# ---------------------------------------------------------------------------


def _today_global_doc_id():
    return f"global_{datetime.now(UTC).strftime('%Y%m%d')}"


def test_record_gas_spend_and_check_global_budget(monkeypatch):
    monkeypatch.setattr(rate_limiting, "GAS_BUDGET_ETH_PER_DAY", 0.01)
    db = FakeFirestoreDb()

    # Under budget: fine.
    rate_limiting.check_global_budget(db)

    # Record enough spend to meet the budget.
    budget_wei = int(0.01 * rate_limiting.WEI_PER_ETH)
    rate_limiting.record_gas_spend(db, gas_used=1, effective_gas_price_wei=budget_wei)

    with pytest.raises(rate_limiting.CircuitBreakerTripped):
        rate_limiting.check_global_budget(db)


def test_global_budget_fails_open_without_firestore():
    rate_limiting.check_global_budget(None)  # must not raise


def test_gas_price_pause_essential_bypasses_non_essential_blocked(monkeypatch):
    monkeypatch.setattr(rate_limiting, "GAS_PAUSE_GWEI", 10)
    high_price_wei = Web3.to_wei(11, "gwei")

    rate_limiting.check_gas_price_pause(high_price_wei, essential=True)  # no raise

    with pytest.raises(rate_limiting.CircuitBreakerTripped):
        rate_limiting.check_gas_price_pause(high_price_wei, essential=False)


def test_gas_price_pause_allows_prices_at_or_under_threshold(monkeypatch):
    monkeypatch.setattr(rate_limiting, "GAS_PAUSE_GWEI", 10)
    rate_limiting.check_gas_price_pause(Web3.to_wei(10, "gwei"), essential=False)


def test_balance_thresholds_warn_only_logs_does_not_raise(monkeypatch):
    rate_limiting.reset_balance_cache()
    monkeypatch.setattr(rate_limiting, "BALANCE_WARN_ETH", 0.30)
    monkeypatch.setattr(rate_limiting, "BALANCE_SOFT_ETH", 0.15)
    monkeypatch.setattr(rate_limiting, "BALANCE_HARD_ETH", 0.05)
    warn_band_wei = int(0.20 * 10**18)  # between soft and warn

    rate_limiting.check_balance_thresholds(lambda: warn_band_wei, essential=False)


def test_balance_thresholds_soft_blocks_non_essential_only(monkeypatch):
    rate_limiting.reset_balance_cache()
    monkeypatch.setattr(rate_limiting, "BALANCE_SOFT_ETH", 0.15)
    monkeypatch.setattr(rate_limiting, "BALANCE_HARD_ETH", 0.05)
    soft_band_wei = int(0.10 * 10**18)  # between hard and soft

    with pytest.raises(rate_limiting.CircuitBreakerTripped):
        rate_limiting.check_balance_thresholds(lambda: soft_band_wei, essential=False)

    rate_limiting.reset_balance_cache()
    rate_limiting.check_balance_thresholds(lambda: soft_band_wei, essential=True)


def test_balance_thresholds_hard_blocks_even_essential(monkeypatch):
    rate_limiting.reset_balance_cache()
    monkeypatch.setattr(rate_limiting, "BALANCE_HARD_ETH", 0.05)
    hard_band_wei = int(0.01 * 10**18)

    with pytest.raises(rate_limiting.CircuitBreakerTripped):
        rate_limiting.check_balance_thresholds(lambda: hard_band_wei, essential=True)


def test_balance_cache_avoids_refetching_within_window(monkeypatch):
    rate_limiting.reset_balance_cache()
    monkeypatch.setattr(rate_limiting, "BALANCE_CACHE_SECONDS", 60)
    calls = {"n": 0}

    def _get_balance():
        calls["n"] += 1
        return 10**18  # 1 ETH, comfortably above every threshold

    rate_limiting.check_balance_thresholds(_get_balance, essential=False)
    rate_limiting.check_balance_thresholds(_get_balance, essential=False)
    assert calls["n"] == 1  # second call served from cache


# ---------------------------------------------------------------------------
# send_contract_transaction (Fix D): no-send-on-estimate-failure + circuit
# breaker wiring. A small fake w3/account/fn_call harness stands in for the
# real chain -- see _install_chain_harness.
# ---------------------------------------------------------------------------


class _FakeEth:
    def __init__(self, balance_wei, base_fee_wei, chain_id=11155111, nonce=7):
        self.balance_wei = balance_wei
        self.base_fee_wei = base_fee_wei
        self.chain_id = chain_id
        self._nonce = nonce

    def get_balance(self, address):
        return self.balance_wei

    def get_block(self, label):
        return {"baseFeePerGas": self.base_fee_wei}

    def get_transaction_count(self, address, block_identifier=None):
        return self._nonce  # confirmed == pending -> get_nonce() never cancels


class _FakeW3:
    def __init__(self, balance_wei, base_fee_wei):
        self.eth = _FakeEth(balance_wei, base_fee_wei)

    def to_wei(self, amount, unit):
        return Web3.to_wei(amount, unit)

    def from_wei(self, amount, unit):
        return Web3.from_wei(amount, unit)


class _FakeFnCall:
    """Minimal stand-in for a bound contract function call
    (`contract.functions.someMethod(...)`)."""

    def __init__(self, estimate_result=1_000_000, estimate_exception=None):
        self._estimate_result = estimate_result
        self._estimate_exception = estimate_exception
        self.build_transaction_calls = []

    def estimate_gas(self, opts):
        if self._estimate_exception is not None:
            raise self._estimate_exception
        return self._estimate_result

    def build_transaction(self, params):
        self.build_transaction_calls.append(params)
        return dict(params)


DEFAULT_BASE_FEE_WEI = Web3.to_wei(1, "gwei")


def _install_chain_harness(
    monkeypatch,
    *,
    balance_wei=10**18,
    base_fee_wei=DEFAULT_BASE_FEE_WEI,
    estimate_exception=None,
    firestore_db=None,
):
    """Wires server.w3 / server.account / server.send_transaction to fakes so
    send_contract_transaction can run for real (estimate -> build -> "send")
    without ever touching a live RPC node. Returns (fn_call, sent) where
    `sent["called"]` records whether the fake send_transaction ran."""
    rate_limiting.reset_balance_cache()
    monkeypatch.setattr(server, "w3", _FakeW3(balance_wei, base_fee_wei))
    monkeypatch.setattr(server, "account", SimpleNamespace(address="0xSigner"))
    monkeypatch.setattr(server, "firestore_db", firestore_db)

    sent = {"called": False}

    def _fake_send_transaction(txn):
        sent["called"] = True
        return (
            SimpleNamespace(hex=lambda: "0xfake"),
            {"gasUsed": 100000, "effectiveGasPrice": base_fee_wei},
        )

    monkeypatch.setattr(server, "send_transaction", _fake_send_transaction)
    fn_call = _FakeFnCall(estimate_exception=estimate_exception)
    return fn_call, sent


def test_estimate_gas_failure_raises_and_never_sends(monkeypatch):
    fn_call, sent = _install_chain_harness(
        monkeypatch, estimate_exception=RuntimeError("execution reverted")
    )

    with pytest.raises(Exception) as exc_info:
        server.send_contract_transaction(fn_call, 200000)

    assert "gas estimation failed" in str(exc_info.value)
    assert sent["called"] is False


def test_happy_path_estimates_with_buffer_and_records_gas_spend(monkeypatch):
    db = FakeFirestoreDb()
    fn_call, sent = _install_chain_harness(monkeypatch, firestore_db=db)

    tx_hash, _receipt = server.send_contract_transaction(fn_call, 200000)

    assert sent["called"] is True
    assert tx_hash.hex() == "0xfake"
    # gas = max(estimate * 1.3, floor) = max(1_000_000 * 1.3, 200000)
    assert fn_call.build_transaction_calls[0]["gas"] == 1_300_000

    spent = db.collection("rateLimits").document(_today_global_doc_id()).get().to_dict()
    assert spent["spentWei"] == 100000 * DEFAULT_BASE_FEE_WEI


def test_global_budget_exceeded_raises_before_touching_chain(monkeypatch):
    monkeypatch.setattr(rate_limiting, "GAS_BUDGET_ETH_PER_DAY", 0.01)
    db = FakeFirestoreDb()
    db.collection("rateLimits").seed(
        _today_global_doc_id(),
        {"spentWei": int(0.01 * rate_limiting.WEI_PER_ETH)},
    )
    fn_call, sent = _install_chain_harness(monkeypatch, firestore_db=db)

    with pytest.raises(rate_limiting.CircuitBreakerTripped):
        server.send_contract_transaction(fn_call, 200000, essential=True)
    assert sent["called"] is False


def test_low_balance_hard_refuses_even_essential_tx(monkeypatch):
    monkeypatch.setattr(rate_limiting, "BALANCE_HARD_ETH", 0.05)
    hard_wei = int(0.01 * 10**18)
    fn_call, sent = _install_chain_harness(monkeypatch, balance_wei=hard_wei)

    with pytest.raises(rate_limiting.CircuitBreakerTripped):
        server.send_contract_transaction(fn_call, 200000, essential=True)
    assert sent["called"] is False


def test_gas_price_pause_blocks_non_essential_but_not_essential(monkeypatch):
    monkeypatch.setattr(rate_limiting, "GAS_PAUSE_GWEI", 10)
    high_base_fee = Web3.to_wei(20, "gwei")  # + 2 gwei tip = 22 gwei effective

    fn_call, sent = _install_chain_harness(monkeypatch, base_fee_wei=high_base_fee)
    with pytest.raises(rate_limiting.CircuitBreakerTripped):
        server.send_contract_transaction(fn_call, 200000, essential=False)
    assert sent["called"] is False

    fn_call2, sent2 = _install_chain_harness(monkeypatch, base_fee_wei=high_base_fee)
    server.send_contract_transaction(fn_call2, 200000, essential=True)
    assert sent2["called"] is True


# ---------------------------------------------------------------------------
# /mint/async route-level: combined mint-action counter (daily + burst)
# ---------------------------------------------------------------------------


def _setup_mint_async(monkeypatch, uid="u1"):
    db = FakeFirestoreDb()
    monkeypatch.setattr(server, "firestore_db", db)
    monkeypatch.setattr(
        server, "fb_firestore", SimpleNamespace(transactional=fake_transactional)
    )
    monkeypatch.setattr(server, "verify_firebase_token", lambda req: uid)
    monkeypatch.setattr(server, "tasks_configured", lambda: True)
    monkeypatch.setattr(server, "gcs_bucket", object())  # truthy; never touched (inline item)
    monkeypatch.setattr(server, "_stash_mint_upload", lambda *a: None)
    monkeypatch.setattr(server, "enqueue_mint_job", lambda jid: None)
    return db


def test_mint_async_daily_cap_429(monkeypatch):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINTS_PER_DAY", 2)
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINT_BURST_PER_MIN", 1000)
    _setup_mint_async(monkeypatch)
    client = server.app.test_client()

    for i in range(2):
        resp = client.post(
            "/mint/async",
            json={"image": "aW1n", "userId": "u1", "uploadId": f"job-{i}"},
        )
        assert resp.status_code == 202

    resp = client.post(
        "/mint/async", json={"image": "aW1n", "userId": "u1", "uploadId": "job-3rd"}
    )
    assert resp.status_code == 429
    assert "retryAfter" in resp.get_json()


def test_mint_async_burst_cap_429(monkeypatch):
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINTS_PER_DAY", 1000)
    monkeypatch.setattr(rate_limiting, "RATE_LIMIT_MINT_BURST_PER_MIN", 2)
    _setup_mint_async(monkeypatch)
    client = server.app.test_client()

    for i in range(2):
        resp = client.post(
            "/mint/async",
            json={"image": "aW1n", "userId": "u1", "uploadId": f"job-{i}"},
        )
        assert resp.status_code == 202

    resp = client.post(
        "/mint/async", json={"image": "aW1n", "userId": "u1", "uploadId": "job-3rd"}
    )
    assert resp.status_code == 429
