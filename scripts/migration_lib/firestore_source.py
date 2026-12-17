"""Read-only Firestore access for the migration driver.

Mirrors `authensnap_server/clear_leaderboard.py`'s `init_firestore()` (same
env var, same target project) but is used here STRICTLY read-only -- this
module never calls `.set()`, `.update()`, `.delete()`, or any other write on
a Firestore reference. Balances are enumerated from the `tokenBalances`
collection, the same collection `server.py`'s `/sync-token-balance` and
`/withdraw-tokens` routes treat as authoritative for TKN's `earnedBalance`
bucket.
"""

import json
import os
from typing import Any

import firebase_admin
from firebase_admin import credentials
from firebase_admin import firestore as fb_firestore

TOKEN_BALANCES_COLLECTION = "tokenBalances"

# Firestore-side bookkeeping doc id for the platform bucket (see
# server.py's /collect-post and /charge-view routes). This is DISTINCT from
# the on-chain `platformWalletHash()` bucket -- the on-chain V1 platform
# balance is read directly from the V1 Token contract's `getPlatformBalance()`
# (see migration_lib/planning.py), never from this Firestore doc. Excluded
# from user-id enumeration so it's never mistaken for a real user.
PLATFORM_DOC_ID = "PLATFORM"

_APP_NAME = "migrate_contracts_v2"


def init_firestore() -> Any:
    """Initializes a read-only firebase_admin Firestore client.

    Uses a separately-named firebase_admin app (not the default one) so
    this can coexist safely if something else in the same process already
    initialized a default app.

    Returns:
        A `google.cloud.firestore.Client` instance.

    Raises:
        RuntimeError: If `FIREBASE_SERVICE_ACCOUNT_JSON` is not set.
    """
    service_account_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON")
    if not service_account_json:
        raise RuntimeError(
            "FIREBASE_SERVICE_ACCOUNT_JSON is not set. Run this from "
            "authensnap_server/ with the server's .env present."
        )
    cred = credentials.Certificate(json.loads(service_account_json))
    try:
        app = firebase_admin.get_app(_APP_NAME)
    except ValueError:
        app = firebase_admin.initialize_app(cred, name=_APP_NAME)
    return fb_firestore.client(app)


def enumerate_known_user_ids(firestore_db: Any) -> list[str]:
    """Returns every known userId, from the `tokenBalances` collection.

    Excludes the Firestore-side `PLATFORM` bookkeeping doc (see
    `PLATFORM_DOC_ID`'s docstring above for why it's handled separately).

    Args:
        firestore_db: A Firestore client (real or fake).

    Returns:
        A list of userId strings, one per known `tokenBalances` doc.
    """
    return [
        doc.id
        for doc in firestore_db.collection(TOKEN_BALANCES_COLLECTION).stream()
        if doc.id != PLATFORM_DOC_ID
    ]


def read_earned_balance(firestore_db: Any, user_id: str) -> float:
    """Reads a single user's `tokenBalances.earnedBalance` (ether-scaled).

    Mirrors `server.py`'s `read_balances()` helper: `earnedBalance` is the
    only on-chain-eligible bucket; `purchasedBalance` is intentionally
    off-chain-only and never migrated on-chain.

    Args:
        firestore_db: A Firestore client (real or fake).
        user_id: The user's Firebase uid.

    Returns:
        The stored `earnedBalance`, or 0.0 if the doc doesn't exist or the
        field is absent.
    """
    doc = firestore_db.collection(TOKEN_BALANCES_COLLECTION).document(user_id).get()
    data = doc.to_dict() if doc.exists else {}
    return (data or {}).get("earnedBalance", 0) or 0
