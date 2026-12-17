# Gas-abuse rate limits

Implements the fixes from `GAS_ABUSE_AUDIT-2026-11-25.md`. All enforcement
lives in `rate_limiting.py`; routes call into it and translate its two
exception types to HTTP responses:

- `rate_limiting.RateLimitExceeded` → **429** `{"error": ..., "retryAfter"?: <seconds>}`
- `rate_limiting.CircuitBreakerTripped` → **503** `{"error": "on-chain operations
  temporarily paused"}` (deliberately generic — never leaks which threshold tripped)

Every number below is read from an env var at process start, with the shown
default when unset. There is no live-reload — changing an env var requires a
redeploy/restart. Firestore docs live in a `rateLimits` collection:
per-uid daily counters at `rateLimits/{uid}_{YYYYMMDD}` (UTC day) and the
global breaker at `rateLimits/global_{YYYYMMDD}`.

## Per-uid daily / burst caps

| Action | Env var(s) | Default | Routes |
|---|---|---|---|
| Combined mint counter | `RATE_LIMIT_MINTS_PER_DAY`, `RATE_LIMIT_MINT_BURST_PER_MIN` | 40/day, 5/min | `/mint` (userId path), `/mint/async`, `/story-upload` (every story is minted), `/stitch` (only when `mint=true`), `/remint-post` |
| Toggle privacy | `RATE_LIMIT_TOGGLE_PER_DAY`, `RATE_LIMIT_TOGGLE_COOLDOWN_SECONDS`, `RATE_LIMIT_TOGGLE_MAX_POSTS` | 2/day, 3600s cooldown, 50 posts/call | `/toggle-privacy` — a call over the post-count cap is rejected (429), never silently truncated |
| Token tx (each counted separately) | `RATE_LIMIT_TOKEN_TX_PER_DAY` | 10/day each | `/export`, `/import`, `/transfer-post`, `/burn` |
| Withdraw | `RATE_LIMIT_WITHDRAW_PER_DAY` | 3/day | `/withdraw-tokens` (the existing $50/day USD value cap is unchanged — this is a separate *call-count* cap) |
| Sync balance | `RATE_LIMIT_SYNC_BALANCE_PER_DAY` | 5/day | `/sync-token-balance` |

`/mint` no longer has an anonymous path at all (see "Closed paths" below), so
every mint-counter check happens after a verified Firebase ID token.

## Global circuit breaker

Enforced inside `send_contract_transaction` (the single choke point every
on-chain write goes through), so it protects every route automatically —
routes don't need to call it themselves.

| Control | Env var(s) | Default | Behavior |
|---|---|---|---|
| Daily ETH budget | `GAS_BUDGET_ETH_PER_DAY` | 0.15 ETH | Once today's recorded spend (real `gasUsed × effectiveGasPrice` from mined receipts) meets the budget, **every** tx is refused — essential or not — until UTC midnight. |
| Gas-price pause | `GAS_PAUSE_GWEI` | 10 gwei | If the effective price (base fee + 2 gwei tip) exceeds this, **non-essential** txs are refused. This is what stops a base-fee-spike drain (per-tx cost is otherwise unbounded in base fee). |
| Low-balance warn | `BALANCE_WARN_ETH` | 0.30 ETH | Logs CRITICAL on every tx below this; does not refuse anything. |
| Low-balance soft | `BALANCE_SOFT_ETH` | 0.15 ETH | Refuses **non-essential** txs below this. |
| Low-balance hard | `BALANCE_HARD_ETH` | 0.05 ETH | Refuses **all** txs below this, essential included. |
| Balance cache | `BALANCE_CACHE_SECONDS` | 60s | The signer's on-chain balance is cached for this long so every tx doesn't re-query the RPC node. |

**`essential`**: `send_contract_transaction(fn_call, gas_limit, essential=False)`
defaults to non-essential. Only two call sites pass `essential=True`:
`run_mint_pipeline`'s mint (shared by `/mint`, `/mint/async`, and the
`/mint/process` worker — the user-facing post-mint path) and the
account-deletion burn loop in `/delete-account`. Everything else — story
mints, `/stitch`, `/remint-post`, `/toggle-privacy`'s burn+remint, `/export`,
`/import`, `/transfer-post`, `/withdraw-tokens`'s on-chain steps,
`/sync-token-balance` — is non-essential and is the first thing paused under
stress.

## Closed / hardened paths (no new env var — behavior change only)

- **`POST /mint` anonymous `walletAddress` path — REMOVED.** The route now
  requires a verified Firebase ID token for `userId`; a `walletAddress`-only
  body gets `401`. (Confirmed no client — glass_mobile only ever calls
  `/mint/async` with an authenticated body.)
- **`POST /sync-token-balance` — ledger-validated.** Any client-supplied
  `additionalAmount` is now ignored. The server recomputes the mintable
  delta itself (`tokenBalances.earnedBalance` − the live on-chain virtual
  balance) and mints only that non-negative delta.
- **`POST /remint-post` — ownership-checked.** The `tokenId` must belong to
  an existing `posts/{tokenId}` document owned by the caller, or the request
  is rejected (`404` if the post doesn't exist, `403` if it belongs to
  someone else) before any metadata pin or mint.
- **`send_contract_transaction` no longer sends on a failed gas estimate.**
  Previously a failed `estimate_gas()` fell back to sending at the hardcoded
  gas floor, which usually just burned gas on a guaranteed on-chain revert.
  It now raises instead, surfacing the estimator's own error.

## Operational note: pin `max-instances=1`

Nonce safety (`get_nonce()` / `tx_lock`) is per-process, not distributed. A
second Cloud Run instance (traffic spike, deploy overlap) would each think it
owns the nonce sequence independently, triggering `get_nonce()`'s
auto-cancel-pending-tx logic against each other — a gas-costing cancellation
storm. **Pin `max-instances=1` in the Cloud Run service config** (console or
`cloudbuild.yaml` substitutions) as a versioned setting; this is
infrastructure config, not something `rate_limiting.py` can enforce in code.

## Local dev / tests

All of the above fails **open** (does nothing, just logs a warning) when
`firestore_db` is `None` — true for local dev without `FIREBASE_SERVICE_ACCOUNT_JSON`
set, and for most unit tests. Production always has Firestore configured, so
this only matters outside of prod. Tests exercising a rate-limited code path
must still monkeypatch `server.firestore_db` to a fake (see
`tests/fakes_common.py`) if the test wants to assert on 429/503 behavior.
