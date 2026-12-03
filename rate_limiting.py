"""Gas-abuse rate limiting: per-uid daily/burst action counters and a global
on-chain circuit breaker (daily ETH budget, gas-price pause, low-balance
halts).

See GAS_ABUSE_AUDIT-2026-11-25.md for the numbers this implements and
docs/RATE_LIMITS.md for the operator-facing summary.

Design notes:
  - Every limit here is a Firestore-backed daily counter under the
    `rateLimits` collection, doc id `f"{uid}_{YYYYMMDD}"` (UTC day), written
    transactionally (same `@fb_firestore.transactional` pattern server.py
    already uses for claim/debit flows) so a burst of concurrent requests
    can't all read the same pre-increment count and all slip through.
  - The global circuit breaker lives in a single doc per day,
    `rateLimits/global_{YYYYMMDD}`, updated with `Increment()` (no
    transaction needed -- an approximate running total is fine for a safety
    valve, and Increment() is itself atomic).
  - This module takes `firestore_db` / `fb_firestore` (the firebase_admin
    firestore module, for its `.transactional` decorator) as explicit
    arguments rather than importing server.py, so it stays import-safe
    (and independently unit-testable) with no live Firestore/web3
    configuration required at import time.
  - Every numeric default below is overridable via an env var of the same
    name, read once at import time -- tests typically monkeypatch the
    module constant directly (e.g. `monkeypatch.setattr(rate_limiting,
    "RATE_LIMIT_MINTS_PER_DAY", 2)`) rather than re-importing with a
    different env.
"""
import logging
import os
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)


class RateLimitExceeded(Exception):
    """A per-uid action cap (daily count, burst count, or cooldown) was hit.

    Routes should catch this and return 429 with
    `{"error": str(exc), "retryAfter": exc.retry_after}` (omit `retryAfter`
    when it's None).
    """

    def __init__(self, message: str, retry_after: "int | None" = None):
        super().__init__(message)
        self.retry_after = retry_after


class CircuitBreakerTripped(Exception):
    """The global on-chain circuit breaker refused a transaction (daily ETH
    budget exhausted, gas price spiked, or signer balance too low).

    Routes should catch this and return 503 with a generic message -- never
    the specific threshold that tripped, which is operational detail an
    attacker shouldn't get for free. `str(exc)` is already generic.
    """


# ---------------------------------------------------------------------------
# Per-uid daily / burst action caps
# ---------------------------------------------------------------------------

RATE_LIMIT_MINTS_PER_DAY = int(os.getenv("RATE_LIMIT_MINTS_PER_DAY", "40"))
RATE_LIMIT_MINT_BURST_PER_MIN = int(os.getenv("RATE_LIMIT_MINT_BURST_PER_MIN", "5"))

RATE_LIMIT_TOGGLE_PER_DAY = int(os.getenv("RATE_LIMIT_TOGGLE_PER_DAY", "2"))
RATE_LIMIT_TOGGLE_MAX_POSTS = int(os.getenv("RATE_LIMIT_TOGGLE_MAX_POSTS", "50"))
RATE_LIMIT_TOGGLE_COOLDOWN_SECONDS = int(
    os.getenv("RATE_LIMIT_TOGGLE_COOLDOWN_SECONDS", str(60 * 60))
)

RATE_LIMIT_TOKEN_TX_PER_DAY = int(os.getenv("RATE_LIMIT_TOKEN_TX_PER_DAY", "10"))
RATE_LIMIT_WITHDRAW_PER_DAY = int(os.getenv("RATE_LIMIT_WITHDRAW_PER_DAY", "3"))
RATE_LIMIT_SYNC_BALANCE_PER_DAY = int(os.getenv("RATE_LIMIT_SYNC_BALANCE_PER_DAY", "5"))


def _today_key(now: datetime) -> str:
    return now.strftime("%Y%m%d")


def _seconds_until_utc_midnight(now: datetime) -> int:
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(0, int((tomorrow - now).total_seconds()))


def _seconds_until_next_minute(now: datetime) -> int:
    next_minute = (now.replace(second=0, microsecond=0)) + timedelta(minutes=1)
    return max(0, int((next_minute - now).total_seconds()))


def _rate_limit_doc(firestore_db, uid, now):
    return firestore_db.collection("rateLimits").document(f"{uid}_{_today_key(now)}")


def check_and_increment(
    firestore_db,
    fb_firestore_mod,
    uid: str,
    action: str,
    *,
    daily_cap: int,
    burst_cap: "int | None" = None,
):
    """Enforce (and, on success, record) one call of `action` by `uid` against
    a daily cap and an optional per-minute burst cap. Raises
    RateLimitExceeded on either cap; otherwise returns None having already
    incremented the stored counters.

    Fails OPEN (logs and returns without incrementing anything) when
    `firestore_db` is None -- production always has Firestore configured;
    this only matters for local/test runs that never wired it up.
    """
    if firestore_db is None:
        logger.warning(
            "rate_limiting: firestore_db not configured; failing OPEN for "
            "uid=%s action=%s",
            uid, action,
        )
        return

    now = datetime.now(timezone.utc)
    doc_ref = _rate_limit_doc(firestore_db, uid, now)
    count_field = f"{action}Count"
    minute_key_field = f"{action}MinuteKey"
    minute_count_field = f"{action}MinuteCount"
    minute_key = now.strftime("%H%M")

    outcome = {}

    @fb_firestore_mod.transactional
    def _txn(transaction):
        snap = doc_ref.get(transaction=transaction)
        data = snap.to_dict() if snap.exists else {}
        count = data.get(count_field, 0)
        if count >= daily_cap:
            outcome["error"] = ("daily", _seconds_until_utc_midnight(now))
            return

        updates = {count_field: count + 1}
        if burst_cap is not None:
            same_minute = data.get(minute_key_field) == minute_key
            minute_count = data.get(minute_count_field, 0) if same_minute else 0
            if minute_count >= burst_cap:
                outcome["error"] = ("burst", _seconds_until_next_minute(now))
                return
            updates[minute_key_field] = minute_key
            updates[minute_count_field] = minute_count + 1

        transaction.set(doc_ref, updates, merge=True)

    _txn(firestore_db.transaction())

    if "error" in outcome:
        kind, retry_after = outcome["error"]
        if kind == "daily":
            raise RateLimitExceeded(
                f"Daily limit reached for this action ({daily_cap}/day). "
                "Please try again tomorrow.",
                retry_after=retry_after,
            )
        raise RateLimitExceeded(
            "Too many requests in a short time. Please slow down.",
            retry_after=retry_after,
        )


def check_mint_limit(firestore_db, fb_firestore_mod, uid: str):
    """Combined mint-action counter: shared across /mint, /mint/async,
    /story-upload's background mint, /stitch, and /remint-post."""
    check_and_increment(
        firestore_db, fb_firestore_mod, uid, "mint",
        daily_cap=RATE_LIMIT_MINTS_PER_DAY,
        burst_cap=RATE_LIMIT_MINT_BURST_PER_MIN,
    )


def check_token_tx_limit(firestore_db, fb_firestore_mod, uid: str, kind: str):
    """export / import / transfer_post / burn each get their own 10/day
    counter (`kind` distinguishes them)."""
    check_and_increment(
        firestore_db, fb_firestore_mod, uid, f"tokenTx_{kind}",
        daily_cap=RATE_LIMIT_TOKEN_TX_PER_DAY,
    )


def check_withdraw_limit(firestore_db, fb_firestore_mod, uid: str):
    check_and_increment(
        firestore_db, fb_firestore_mod, uid, "withdraw",
        daily_cap=RATE_LIMIT_WITHDRAW_PER_DAY,
    )


def check_sync_balance_limit(firestore_db, fb_firestore_mod, uid: str):
    check_and_increment(
        firestore_db, fb_firestore_mod, uid, "syncBalance",
        daily_cap=RATE_LIMIT_SYNC_BALANCE_PER_DAY,
    )


def enforce_toggle_max_posts(post_count: int):
    """`/toggle-privacy` caps posts processed per CALL (not a daily counter --
    a single huge account must split the flip over multiple days). Raises
    RateLimitExceeded (429) rather than silently truncating, so the client
    knows to retry later instead of believing only some posts were toggled.
    """
    if post_count > RATE_LIMIT_TOGGLE_MAX_POSTS:
        raise RateLimitExceeded(
            f"This account has more than {RATE_LIMIT_TOGGLE_MAX_POSTS} posts; "
            "privacy can only be toggled for up to "
            f"{RATE_LIMIT_TOGGLE_MAX_POSTS} posts per request. Please try "
            "again later (it may take more than one request)."
        )


def check_toggle_rate_limit(firestore_db, fb_firestore_mod, uid: str):
    """`/toggle-privacy`: 2 calls/day + a 1h cooldown between calls, both
    tracked on the same per-uid daily doc as the mint counters."""
    if firestore_db is None:
        logger.warning(
            "rate_limiting: firestore_db not configured; failing OPEN for "
            "uid=%s action=togglePrivacy",
            uid,
        )
        return

    now = datetime.now(timezone.utc)
    doc_ref = _rate_limit_doc(firestore_db, uid, now)
    outcome = {}

    @fb_firestore_mod.transactional
    def _txn(transaction):
        snap = doc_ref.get(transaction=transaction)
        data = snap.to_dict() if snap.exists else {}

        last_toggle_at = data.get("lastToggleAt")
        if last_toggle_at is not None:
            elapsed = (now - last_toggle_at).total_seconds()
            if elapsed < RATE_LIMIT_TOGGLE_COOLDOWN_SECONDS:
                outcome["error"] = (
                    "cooldown",
                    int(RATE_LIMIT_TOGGLE_COOLDOWN_SECONDS - elapsed),
                )
                return

        count = data.get("togglePrivacyCount", 0)
        if count >= RATE_LIMIT_TOGGLE_PER_DAY:
            outcome["error"] = ("daily", _seconds_until_utc_midnight(now))
            return

        transaction.set(
            doc_ref,
            {"togglePrivacyCount": count + 1, "lastToggleAt": now},
            merge=True,
        )

    _txn(firestore_db.transaction())

    if "error" in outcome:
        kind, retry_after = outcome["error"]
        if kind == "cooldown":
            message = "Please wait before toggling privacy again."
        else:
            message = (
                f"Daily limit reached for toggling privacy "
                f"({RATE_LIMIT_TOGGLE_PER_DAY}/day). Please try again "
                "tomorrow."
            )
        raise RateLimitExceeded(message, retry_after=retry_after)


# ---------------------------------------------------------------------------
# Global circuit breaker: daily ETH budget, gas-price pause, low-balance halt
# ---------------------------------------------------------------------------

GAS_BUDGET_ETH_PER_DAY = float(os.getenv("GAS_BUDGET_ETH_PER_DAY", "0.15"))
GAS_PAUSE_GWEI = float(os.getenv("GAS_PAUSE_GWEI", "10"))
BALANCE_WARN_ETH = float(os.getenv("BALANCE_WARN_ETH", "0.30"))
BALANCE_SOFT_ETH = float(os.getenv("BALANCE_SOFT_ETH", "0.15"))
BALANCE_HARD_ETH = float(os.getenv("BALANCE_HARD_ETH", "0.05"))
BALANCE_CACHE_SECONDS = float(os.getenv("BALANCE_CACHE_SECONDS", "60"))

WEI_PER_ETH = 10**18
GWEI_PER_ETH = 10**9

_PAUSED_MESSAGE = "on-chain operations temporarily paused"


def _global_doc(firestore_db, now):
    return firestore_db.collection("rateLimits").document(f"global_{_today_key(now)}")


def record_gas_spend(firestore_db, gas_used, effective_gas_price_wei):
    """Best-effort, non-transactional running total of actual ETH spent
    today (`gas_used * effective_gas_price`, in wei) -- called once a tx is
    mined, with the REAL receipt numbers (not the pre-send estimate).
    Increment() is itself atomic, so no transaction is needed for a
    safety-valve counter like this."""
    if firestore_db is None or not gas_used or not effective_gas_price_wei:
        return
    try:
        from google.cloud.firestore_v1.transforms import Increment

        now = datetime.now(timezone.utc)
        spent_wei = int(gas_used) * int(effective_gas_price_wei)
        _global_doc(firestore_db, now).set(
            {"spentWei": Increment(spent_wei)}, merge=True
        )
    except Exception:
        logger.exception("rate_limiting: failed to record gas spend (non-fatal)")


def check_global_budget(firestore_db):
    """Refuse to start a new on-chain tx once today's recorded spend meets
    or exceeds GAS_BUDGET_ETH_PER_DAY. Applies to every tx, essential or
    not -- this is the last-resort wallet-drain backstop."""
    if firestore_db is None:
        logger.warning(
            "rate_limiting: firestore_db not configured; failing OPEN for "
            "global budget check"
        )
        return
    now = datetime.now(timezone.utc)
    snap = _global_doc(firestore_db, now).get()
    spent_wei = (snap.to_dict() or {}).get("spentWei", 0) if snap.exists else 0
    budget_wei = int(GAS_BUDGET_ETH_PER_DAY * WEI_PER_ETH)
    if spent_wei >= budget_wei:
        logger.critical(
            "rate_limiting: global daily gas budget exhausted (%s wei spent "
            "of %s wei budget)",
            spent_wei, budget_wei,
        )
        raise CircuitBreakerTripped(_PAUSED_MESSAGE)


def check_gas_price_pause(effective_price_wei: int, essential: bool):
    """Halt NON-essential txs when the effective gas price (base fee + tip)
    exceeds GAS_PAUSE_GWEI -- this, not the per-user caps, is what stops a
    base-fee-spike drain (per-tx cost is otherwise unbounded in base fee)."""
    if essential:
        return
    pause_wei = int(GAS_PAUSE_GWEI * GWEI_PER_ETH)
    if effective_price_wei > pause_wei:
        logger.warning(
            "rate_limiting: effective gas price %s wei above pause "
            "threshold; refusing non-essential tx",
            effective_price_wei,
        )
        raise CircuitBreakerTripped(_PAUSED_MESSAGE)


_balance_cache = {"wei": None, "checked_at": 0.0}


def reset_balance_cache():
    """Test helper: clear the cached signer balance so the next
    check_balance_thresholds call re-fetches it."""
    _balance_cache["wei"] = None
    _balance_cache["checked_at"] = 0.0


def check_balance_thresholds(get_balance_wei, essential: bool):
    """Low-balance halts on the signer wallet, cached for
    BALANCE_CACHE_SECONDS so every tx doesn't re-query the RPC node.
    `get_balance_wei` is a zero-arg callable (e.g.
    `lambda: w3.eth.get_balance(account.address)`), injected so this stays
    web3-free and independently testable.

      < BALANCE_WARN_ETH  -> CRITICAL log only (tx proceeds)
      < BALANCE_SOFT_ETH  -> refuse NON-essential txs
      < BALANCE_HARD_ETH  -> refuse ALL txs, essential included
    """
    now_ts = time.time()
    if (
        _balance_cache["wei"] is None
        or (now_ts - _balance_cache["checked_at"]) >= BALANCE_CACHE_SECONDS
    ):
        _balance_cache["wei"] = get_balance_wei()
        _balance_cache["checked_at"] = now_ts

    balance_eth = _balance_cache["wei"] / WEI_PER_ETH

    if balance_eth < BALANCE_HARD_ETH:
        logger.critical(
            "rate_limiting: signer balance %.5f ETH below HARD floor %.5f "
            "ETH; refusing ALL on-chain tx",
            balance_eth, BALANCE_HARD_ETH,
        )
        raise CircuitBreakerTripped(_PAUSED_MESSAGE)

    if balance_eth < BALANCE_SOFT_ETH and not essential:
        logger.warning(
            "rate_limiting: signer balance %.5f ETH below soft floor %.5f "
            "ETH; refusing non-essential on-chain tx",
            balance_eth, BALANCE_SOFT_ETH,
        )
        raise CircuitBreakerTripped(_PAUSED_MESSAGE)

    if balance_eth < BALANCE_WARN_ETH:
        logger.critical(
            "rate_limiting: signer balance %.5f ETH below warn threshold "
            "%.5f ETH",
            balance_eth, BALANCE_WARN_ETH,
        )
