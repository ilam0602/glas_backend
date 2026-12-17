from flask import Flask, request, jsonify, redirect
from flask_cors import CORS
from web3 import Web3
from web3.datastructures import AttributeDict
import os
import io
import json
import base64
import re
import hashlib
import math
import subprocess
import secrets
import tempfile
import shutil
import uuid
import threading
import time
from datetime import datetime, timezone
import requests
import stripe
from dotenv import load_dotenv
from hexbytes import HexBytes
from openai import OpenAI
from PIL import Image as PILImage
import firebase_admin
from firebase_admin import credentials, storage, firestore as fb_firestore
from firebase_admin import auth as firebase_auth
from firebase_admin import messaging
from google.cloud.firestore_v1.transforms import Increment as FirestoreIncrement
from google.cloud.firestore_v1 import SERVER_TIMESTAMP
from google.cloud.firestore_v1.base_query import FieldFilter
from google.api_core.exceptions import AlreadyExists, NotFound
from cryptography.fernet import Fernet
from google.cloud import storage as gcs_storage
from economy_v2 import (
    creator_earning_usd,
    spend_view_credits,
    accrue_earning_usd,
    settle_earning_usd,
    view_credit_row,
    earning_row,
    InsufficientCredits,
    InsufficientEarnings,
)
from payout_provider import (
    get_payout_provider,
    create_bridge_kyc_link,
    crossmint_register_user,
    crossmint_create_recipient_wallet,
    stripe_create_connect_account,
    stripe_create_account_link,
    verify_bridge_webhook,
    verify_crossmint_webhook,
)
import csam_screening
import rate_limiting

# Load environment variables from .env file
load_dotenv()

RPC_URL = os.getenv("SEPOLIA_RPC_URL")
PRIVATE_KEY = os.getenv("PRIVATE_KEY")
CONTRACT_ADDRESS = os.getenv("CONTRACT_ADDRESS")
TOKEN_CONTRACT_ADDRESS = os.getenv("TOKEN_CONTRACT_ADDRESS")
GLAS_CONTRACT_ADDRESS = os.getenv("GLAS_CONTRACT_ADDRESS")

# Pinata API keys — Filebase is the sole pinning path now (see FILEBASE_ENABLED
# below); these are retained ONLY so we can keep unpinning legacy content that
# was pinned to Pinata before Filebase existed (see _unpin_from_pinata).
PINATA_API_KEY = os.getenv("PINATA_API_KEY")
PINATA_SECRET_API_KEY = os.getenv("PINATA_SECRET_API_KEY")


def _pinata_headers(content_json=False):
    """Pinata auth headers (optionally with a JSON Content-Type)."""
    headers = {
        "pinata_api_key": PINATA_API_KEY,
        "pinata_secret_api_key": PINATA_SECRET_API_KEY,
    }
    if content_json:
        headers["Content-Type"] = "application/json"
    return headers

# Filebase — sole IPFS pinning provider (IPFS-backed S3, cheaper + higher
# request limits than Pinata). Required at startup (see the RuntimeError check
# below); there is no pinning fallback anymore. Content addressing means the
# ipfs:// CIDs it produces are identical to what Pinata would have produced for
# the same bytes, so tokenURIs stay standard and portable.
FILEBASE_KEY = os.getenv("FILEBASE_KEY")
FILEBASE_SECRET = os.getenv("FILEBASE_SECRET")
FILEBASE_BUCKET = os.getenv("FILEBASE_BUCKET")
FILEBASE_ENDPOINT = os.getenv("FILEBASE_ENDPOINT", "https://s3.filebase.com")
FILEBASE_ENABLED = bool(FILEBASE_KEY and FILEBASE_SECRET and FILEBASE_BUCKET)
# Gateway used to build https URLs inside ERC-721 metadata JSON (provider-neutral;
# override with your Filebase dedicated gateway for faster marketplace previews).
IPFS_GATEWAY = os.getenv("IPFS_GATEWAY", "https://ipfs.io/ipfs/")
# Public gateway that GET /ipfs/<cid> redirects to. This is gateway.pinata.cloud
# because that's what glass_mobile already renders from today, so switching
# media through our own /ipfs/<cid> route (for blocklist enforcement) doesn't
# change which bytes end up on screen. It is a PUBLIC gateway, unrelated to our
# Pinata pinning account/credentials above -- it would resolve any CID pinned
# by anyone, on any provider, the same way ipfs.io or any other gateway would.
IPFS_REDIRECT_GATEWAY = os.getenv(
    "IPFS_REDIRECT_GATEWAY", "https://gateway.pinata.cloud/ipfs/"
)

# Placeholder image used in the PUBLIC on-chain metadata of PRIVATE posts. Private
# media is never published to public IPFS, so its NFT metadata must not point at the
# real media — it points here instead. Host a real asset at this URL (or override via
# env) so marketplaces/explorers show a neutral "private post" image.
PRIVATE_POST_PLACEHOLDER_IMAGE = os.getenv(
    "PRIVATE_POST_PLACEHOLDER_IMAGE", "https://glassocial.com/assets/private-post.png"
)

# Stripe for token purchases
stripe.api_key = os.getenv("STRIPE_SECRET_KEY")

# OpenAI for content moderation
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
# timeout bounds every moderation call (vision + whisper); callers already
# catch and fall back, so a hung OpenAI request can no longer stall a mint.
openai_client = OpenAI(api_key=OPENAI_API_KEY, timeout=120) if OPENAI_API_KEY else None

# Shared secret for the Cloud Scheduler -> /cleanup-expired-stories call
CLEANUP_SECRET = os.getenv("CLEANUP_SECRET")

# Firebase Admin SDK for Firestore (follower lookups, etc.)
FIREBASE_SERVICE_ACCOUNT_JSON = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON")
FIREBASE_STORAGE_BUCKET = os.getenv(
    "FIREBASE_STORAGE_BUCKET", "authensnapmobiletest.firebasestorage.app"
)

firebase_app = None
if FIREBASE_SERVICE_ACCOUNT_JSON:
    cred = credentials.Certificate(json.loads(FIREBASE_SERVICE_ACCOUNT_JSON))
    firebase_app = firebase_admin.initialize_app(
        cred,
        {
            "storageBucket": FIREBASE_STORAGE_BUCKET,
        },
    )
    print(f"Firebase Admin SDK initialized with bucket: {FIREBASE_STORAGE_BUCKET}")
else:
    print(
        "WARNING: FIREBASE_SERVICE_ACCOUNT_JSON not set in .env."
    )

# Firestore client for reading follower relationships (unlock-post)
firestore_db = fb_firestore.client() if firebase_app else None

# Google Cloud Storage client for HQ media uploads
# Locally: set GCS_SERVICE_ACCOUNT_JSON in .env with the backend-gcs key.
# Cloud Run: leave unset — the attached service account is used automatically.
GCS_SERVICE_ACCOUNT_JSON = os.getenv("GCS_SERVICE_ACCOUNT_JSON")
GCS_BUCKET_NAME = os.getenv("GCS_BUCKET_NAME", "glas-hidef")
try:
    if GCS_SERVICE_ACCOUNT_JSON:
        from google.oauth2 import service_account as sa_auth
        gcs_credentials = sa_auth.Credentials.from_service_account_info(
            json.loads(GCS_SERVICE_ACCOUNT_JSON)
        )
        gcs_client = gcs_storage.Client(credentials=gcs_credentials, project=gcs_credentials.project_id)
    else:
        gcs_client = gcs_storage.Client()
    gcs_bucket = gcs_client.bucket(GCS_BUCKET_NAME)
    print(f"GCS client initialized with bucket: {GCS_BUCKET_NAME}")
except Exception as e:
    gcs_client = None
    gcs_bucket = None
    print(f"WARNING: GCS client init failed: {e}. HQ media upload disabled.")

# Max size (bytes) accepted for client-uploaded video via /mint/upload-url.
MAX_VIDEO_BYTES = int(os.getenv("MAX_VIDEO_BYTES", str(150 * 1024 * 1024)))

# Cloud Tasks: async minting. When all TASKS_* are set, /mint/async enqueues a
# task that calls /mint/process (so the mint survives the app closing); if not
# set, /mint/async runs the mint inline so the app still works pre-infra.
TASKS_PROJECT = os.getenv("TASKS_PROJECT")
TASKS_LOCATION = os.getenv("TASKS_LOCATION")
TASKS_QUEUE = os.getenv("TASKS_QUEUE")
TASKS_TARGET_URL = os.getenv("TASKS_TARGET_URL")  # full URL to /mint/process
TASKS_INVOKER_SA_EMAIL = os.getenv("TASKS_INVOKER_SA_EMAIL")
MINT_WORKER_SECRET = os.getenv("MINT_WORKER_SECRET")

# A mint job stuck in "queued"/"processing" longer than this is presumed dead —
# the worker was hard-killed (OOM, crash, deploy mid-mint) so its except block
# never marked the job failed — and is swept to "failed" so the client's
# pending card can enter the repost/discard recovery flow. Must comfortably
# exceed the longest legitimate mint: the Cloud Run request timeout bounds a
# worker run, and the on-chain receipt wait alone caps at 180s.
STALE_MINT_JOB_MINUTES = int(os.getenv("STALE_MINT_JOB_MINUTES", "15"))

_tasks_client = None


def _get_tasks_client():
    global _tasks_client
    if _tasks_client is None:
        from google.cloud import tasks_v2
        _tasks_client = tasks_v2.CloudTasksClient()
    return _tasks_client


def tasks_configured() -> bool:
    return all(
        [
            TASKS_PROJECT,
            TASKS_LOCATION,
            TASKS_QUEUE,
            TASKS_TARGET_URL,
            TASKS_INVOKER_SA_EMAIL,
        ]
    )


# Encryption key for private post URLs
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY")
if not ENCRYPTION_KEY:
    ENCRYPTION_KEY = Fernet.generate_key().decode()
    print(
        f"WARNING: No ENCRYPTION_KEY in .env. Generated temporary key: {ENCRYPTION_KEY}"
    )
    print(
        "Add this to your .env to persist across restarts: ENCRYPTION_KEY="
        + ENCRYPTION_KEY
    )
fernet = Fernet(
    ENCRYPTION_KEY.encode() if isinstance(ENCRYPTION_KEY, str) else ENCRYPTION_KEY
)



def encrypt_url(url: str) -> str:
    """Encrypt a URL string using Fernet symmetric encryption."""
    return fernet.encrypt(url.encode()).decode()


def decrypt_url(encrypted: str) -> str:
    """Decrypt a Fernet-encrypted URL string."""
    return fernet.decrypt(encrypted.encode()).decode()


def verify_firebase_token(req):
    """Extract and verify Firebase ID token from Authorization header."""
    auth_header = req.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    token = auth_header.split("Bearer ")[1]
    try:
        decoded = firebase_auth.verify_id_token(token)
        return decoded["uid"]
    except Exception:
        return None


def _require_uid(claimed_uid):
    """Bind a money/mint action to its authenticated caller. Returns a Flask error
    response to return immediately, or None to proceed:
      - 401 if the request has no valid Firebase bearer token,
      - 403 if the verified uid isn't `claimed_uid` (the body's userId/fromUserId).
    Use on any endpoint that acts on a user's tokens/posts so a caller can never
    pass someone else's id. (Server-to-server workers authenticate differently and
    don't use this.)"""
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if uid != claimed_uid:
        return jsonify({"error": "Forbidden"}), 403
    return None


def _rate_limit_response(e: rate_limiting.RateLimitExceeded):
    """429 response for a per-uid rate_limiting.RateLimitExceeded. Includes
    `retryAfter` (seconds) only when the limiter computed one."""
    body = {"error": str(e)}
    if e.retry_after is not None:
        body["retryAfter"] = e.retry_after
    return jsonify(body), 429


def _circuit_breaker_response(e: rate_limiting.CircuitBreakerTripped):
    """503 response for a tripped global circuit breaker. `str(e)` is
    already a generic message (rate_limiting never surfaces the specific
    threshold that tripped)."""
    return jsonify({"error": str(e)}), 503


if not (RPC_URL and PRIVATE_KEY and CONTRACT_ADDRESS):
    raise Exception("Missing one or more required environment variables.")

# Filebase is the sole IPFS pinning provider now -- fail fast rather than let a
# deploy that's missing Filebase env silently fall back to a Pinata pinning
# path that no longer exists. PINATA_API_KEY/PINATA_SECRET_API_KEY are optional
# and unpin-only (see _unpin_from_pinata) -- they are not a substitute here.
if not FILEBASE_ENABLED:
    raise RuntimeError(
        "Filebase is not configured: set FILEBASE_KEY/FILEBASE_SECRET/"
        "FILEBASE_BUCKET. Pinata keys, if set, are unpin-only and cannot "
        "serve as a pinning fallback."
    )

# Connect to Sepolia node
w3 = Web3(Web3.HTTPProvider(RPC_URL))
if not w3.is_connected():
    raise Exception("Could not connect to Ethereum node.")

# Load the contract ABI
try:
    with open("AuthenSnap.json", "r") as f:
        fullJson = json.load(f)
        abi = fullJson["abi"]
except Exception as e:
    raise Exception("Could not load AuthenSnap.json: " + str(e))

# Instantiate contract (make sure the address is checksummed)
contract = w3.eth.contract(address=Web3.to_checksum_address(CONTRACT_ADDRESS), abi=abi)

# Provenance stamped onto every NEW post doc (posts/{tokenId}.contractAddress /
# .chainId -- see the shared schema in MIGRATION_RUNBOOK.md). Read ONCE here at
# startup, not per-request: the contract this process mints against, and the
# chain it's deployed on, never change over the life of the process.
POST_CONTRACT_ADDRESS = Web3.to_checksum_address(CONTRACT_ADDRESS)
POST_CHAIN_ID = w3.eth.chain_id

# Load the Token contract ABI
token_contract = None
if TOKEN_CONTRACT_ADDRESS:
    try:
        with open("Token.json", "r") as f:
            token_json = json.load(f)
            token_abi = token_json["abi"]
        token_contract = w3.eth.contract(
            address=Web3.to_checksum_address(TOKEN_CONTRACT_ADDRESS), abi=token_abi
        )
        print(f"Token contract loaded at {TOKEN_CONTRACT_ADDRESS}")
    except Exception as e:
        print(f"Warning: Could not load Token.json: {e}")

# Load the Glas contract ABI
glas_contract = None
if GLAS_CONTRACT_ADDRESS:
    try:
        with open("Glas.json", "r") as f:
            glas_json = json.load(f)
            glas_abi = glas_json["abi"]
        glas_contract = w3.eth.contract(
            address=Web3.to_checksum_address(GLAS_CONTRACT_ADDRESS), abi=glas_abi
        )
        print(f"Glas contract loaded at {GLAS_CONTRACT_ADDRESS}")
    except Exception as e:
        print(f"Warning: Could not load Glas.json: {e}")

# Get account object from the private key
account = w3.eth.account.from_key(PRIVATE_KEY)

app = Flask(__name__)
CORS(app, origins=[
    "http://localhost:3000",
    "http://localhost:3001",
    "https://glassocial.com",
    "https://www.glassocial.com",
    "https://glas-verified-social-reality-486202920754.us-central1.run.app",
    "https://glas-mod-client-486202920754.us-central1.run.app",
])

# ============================================================
# GLAS Withdrawal Constants
# ============================================================
DEFAULT_COLLECT_PRICE = 5  # default price (VW) to collect a post
PLATFORM_COLLECT_CUT = 0.5  # platform's cut of a collect, mirrors client collectSplit()
SYNC_THRESHOLD = 1000  # creator earnings delta that triggers an on-chain balance sync
STABLE_TOKEN_USD_RATE = 1000  # 1000 stable tokens = $1
WITHDRAWAL_FEE_PERCENT = 0.05  # 5% fee
DAILY_WITHDRAWAL_CAP_USD = 50.0  # $50/day per user
POOL_DRAIN_CAP_PERCENT = 0.10  # max 10% of pool per withdrawal
BURN_ADDRESS = "0x000000000000000000000000000000000000dEaD"


def collect_split(price):
    """Collect price -> (effective_price, creator_earns, platform_cut).
    Mirrors the client collectSplit(): p=max(0,price); platform=min(0.5,p); creator=p-platform."""
    p = max(0, price)
    platform_cut = min(PLATFORM_COLLECT_CUT, p)
    creator_earns = p - platform_cut
    return (p, creator_earns, platform_cut)


class InsufficientFunds(Exception):
    pass


def read_balances(doc_dict):
    """Return (purchasedBalance, earnedBalance). Each bucket resolves
    independently: purchased falls back to legacy `balance` whenever
    `purchasedBalance` is absent (even if `earnedBalance` was already written),
    so an earning credit on a legacy doc can never strand the spendable balance."""
    d = doc_dict or {}
    purchased = d["purchasedBalance"] if "purchasedBalance" in d else d.get("balance", 0)
    earned = d.get("earnedBalance", 0)
    return (purchased, earned)


def spend_purchased(purchased, earned, amount):
    """Debit an in-app spend from the purchased bucket ONLY. Earned is never
    touched (keystone invariant). Raises InsufficientFunds if purchased < amount."""
    if purchased < amount:
        raise InsufficientFunds()
    return (purchased - amount, earned)


def credit_earned(purchased, earned, amount):
    """Credit creator earnings to the earned bucket ONLY."""
    return (purchased, earned + amount)


def debit_earned(purchased, earned, amount):
    """Debit a withdrawal from the earned bucket ONLY. Purchased is never
    touched (keystone invariant). Raises InsufficientFunds if earned < amount."""
    if earned < amount:
        raise InsufficientFunds()
    return (purchased, earned - amount)


def token_ledger_row(user_id, bucket, delta, reason, related_user_id=None, token_id=None):
    """Build a tokenTransactions audit row. `bucket` in {'purchased','earned'};
    `reason` in {purchase, signup_grant, collect_spend, view_spend,
    collect_earning, view_earning, withdrawal}."""
    return {
        "userId": user_id,
        "bucket": bucket,
        "delta": delta,
        "reason": reason,
        "relatedUserId": related_user_id,
        "tokenId": token_id,
        "createdAt": datetime.now(timezone.utc),
    }


# ============================================================
# Explore Feed Ranking Constants
# ============================================================
COMMENT_WEIGHT = 3.0
GRAVITY = 1.5
INITIAL_RANK_SCORE = 0.354  # 1 / 2^1.5
# Related-feed candidate pool: how many top-ranked posts we scan when building
# a post's "related" list. Related-by-tag posts are surfaced from within this
# pool, so it also bounds how deep the related feed can page. Fine for the
# current dataset; revisit (composite index + rankScore cursor) as posts grow.
RELATED_POOL_SIZE = 300


def compute_rank_score(likes_count, comments_count, created_at_seconds):
    """
    Hacker News-style ranking: (engagement + 1) / (age_hours + 2) ^ gravity
    Returns a float score.
    """
    import time

    engagement = likes_count + (comments_count * COMMENT_WEIGHT)
    now = time.time()
    age_hours = max(0, (now - created_at_seconds) / 3600.0)
    score = (engagement + 1) / ((age_hours + 2) ** GRAVITY)
    return score


def get_daily_withdrawal_usd(user_id: str) -> float:
    """Query Firestore for total USD withdrawn by user in the last 24 hours."""
    if not firestore_db:
        return 0.0
    try:
        from datetime import datetime, timedelta

        cutoff = datetime.utcnow() - timedelta(hours=24)
        withdrawals_ref = (
            firestore_db.collection("withdrawalHistory")
            .document(user_id)
            .collection("withdrawals")
            .where("timestamp", ">=", cutoff)
        )
        total = 0.0
        for doc in withdrawals_ref.stream():
            total += doc.to_dict().get("usdValue", 0.0)
        return total
    except Exception as e:
        print(f"Error querying withdrawal history: {e}")
        return 0.0


def record_withdrawal(
    user_id: str, usd_value: float, glas_amount: float, stable_burned: float
):
    """Log a withdrawal to Firestore."""
    if not firestore_db:
        return
    try:
        from datetime import datetime

        firestore_db.collection("withdrawalHistory").document(user_id).collection(
            "withdrawals"
        ).add(
            {
                "usdValue": usd_value,
                "glasAmount": glas_amount,
                "stableBurned": stable_burned,
                "timestamp": datetime.utcnow(),
            }
        )
    except Exception as e:
        print(f"Error recording withdrawal: {e}")


PHONE_HASH_SALT = os.environ.get("PHONE_HASH_SALT", "")
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")


def normalize_phone_e164(raw: str):
    """Strip spaces/dashes/parens and return an E.164 string, or None if invalid."""
    if not raw:
        return None
    cleaned = re.sub(r"[\s\-()]", "", raw)
    return cleaned if _E164_RE.match(cleaned) else None


def hash_phone_number(e164: str, salt: str) -> str:
    """Salted SHA-256 of an E.164 phone number — the uniqueness index key."""
    return hashlib.sha256((salt + e164).encode()).hexdigest()


# Alphabet excludes visually ambiguous characters (0/O, 1/I/L).
REFERRAL_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
REFERRAL_CODE_LENGTH = 7
REFERRAL_CODE_MAX_ATTEMPTS = 10


def generate_referral_code() -> str:
    """Generate a random 7-char referral code from the collision-safe alphabet."""
    return "".join(
        secrets.choice(REFERRAL_CODE_ALPHABET) for _ in range(REFERRAL_CODE_LENGTH)
    )


def assign_referral_code(user_id: str) -> str:
    """
    Generate and atomically reserve a unique referral code for user_id,
    then persist it onto their own user doc (users/{uid}.referralCode) so
    the mobile client can read it back. Uses Firestore's create() (fails
    if the doc already exists) as the uniqueness gate instead of a full
    transaction, retrying on collision. Raises RuntimeError if no free
    code is found within the attempt budget.
    """
    for _ in range(REFERRAL_CODE_MAX_ATTEMPTS):
        code = generate_referral_code()
        code_ref = firestore_db.collection("referralCodes").document(code)
        try:
            code_ref.create({"userId": user_id})
            _rewards_ref(user_id).set({"referralCode": code}, merge=True)
            return code
        except AlreadyExists:
            continue
    raise RuntimeError(
        f"Could not generate a unique referral code after {REFERRAL_CODE_MAX_ATTEMPTS} attempts"
    )


def ensure_referral_code(user_id: str, user_data=None):
    """
    Return an existing referral code for user_id or assign one if missing.
    Also repairs the referralCodes reverse lookup when possible. Returns
    (code, created), where created is True only when a new code was assigned.
    """
    # referralCode now lives on the private rewards subdoc (with a legacy
    # fallback inside _get_rewards). The user_data arg is kept for backward
    # compatibility but is no longer the source for the code.
    existing_code = _get_rewards(user_id).get("referralCode")
    if existing_code:
        code_ref = firestore_db.collection("referralCodes").document(existing_code)
        try:
            code_ref.create({"userId": user_id})
        except AlreadyExists:
            code_doc = code_ref.get()
            code_owner = code_doc.to_dict().get("userId") if code_doc.exists else None
            if code_owner and code_owner != user_id:
                new_code = assign_referral_code(user_id)
                return new_code, True
        return existing_code, False

    return assign_referral_code(user_id), True


REWARDS_FIELDS = (
    "points",
    "referralCode",
    "referredBy",
    "phoneVerified",
    "phoneVerifiedAt",
)


def _rewards_ref(user_id: str):
    """Owner-only private rewards subdoc: users/{uid}/private/rewards.

    The server (firebase-admin) is the ONLY writer. The client reads this
    subdoc for the owner only. Holds the money-adjacent reward fields that
    used to live on the public users/{uid} doc (see REWARDS_FIELDS).
    """
    return (
        firestore_db.collection("users")
        .document(user_id)
        .collection("private")
        .document("rewards")
    )


def _get_rewards(user_id: str) -> dict:
    """Return the rewards subdoc dict for user_id.

    Falls back to the legacy top-level fields on users/{uid} when the subdoc
    doesn't exist yet, so un-migrated users keep working during the transition.
    Returns {} if neither the subdoc nor a legacy user doc exists.
    """
    if not firestore_db:
        return {}
    snap = _rewards_ref(user_id).get()
    if snap.exists:
        return snap.to_dict() or {}
    # Legacy fallback: the fields still live on the top-level user doc.
    user_doc = firestore_db.collection("users").document(user_id).get()
    if not user_doc.exists:
        return {}
    user_data = user_doc.to_dict() or {}
    return {f: user_data[f] for f in REWARDS_FIELDS if f in user_data}


def _award_points(
    user_id: str,
    delta: int,
    reason: str,
    dedup_id: str,
    related_user_id=None,
    token_id=None,
) -> bool:
    """
    Idempotently credit `delta` points to user_id AND write an audit row to
    `pointTransactions`, together in one transaction. `dedup_id` is the
    deterministic ledger doc id — its existence is the once-only guard (daily
    caps encode the UTC date in the id; one-time credits omit it). Returns True
    if credited, False if this exact award already happened (dedup hit). Never
    raises for the dedup case — callers treat False as a silent no-op.

    The ledger is the reconciliation source of truth: every point ever granted
    has a row here with who/why/when/related-user/tokenId.
    """
    if delta <= 0 or not firestore_db:
        return False

    ledger_ref = firestore_db.collection("pointTransactions").document(dedup_id)
    rewards_ref = _rewards_ref(user_id)
    now = datetime.now(timezone.utc)

    @fb_firestore.transactional
    def _run(txn):
        if ledger_ref.get(transaction=txn).exists:
            return False
        txn.set(
            ledger_ref,
            {
                "userId": user_id,
                "delta": delta,
                "reason": reason,
                "relatedUserId": related_user_id,
                "tokenId": token_id,
                "createdAt": now,
            },
        )
        txn.set(rewards_ref, {"points": FirestoreIncrement(delta)}, merge=True)
        return True

    return _run(firestore_db.transaction())


def post_point_value(media_type: str, duration_seconds) -> int:
    """Points a single post earns: +1 photo, +2 video >= 30s, 0 shorter video."""
    if media_type == "video":
        return (
            2
            if duration_seconds is not None
            and duration_seconds >= LONG_VIDEO_THRESHOLD_SECONDS
            else 0
        )
    return 1


def autoflag_should_flag(reports_count, likes_count, moderation_status):
    """User-report auto-flag rule. Only the server calls this.

    Flags when there are at least 5 reports AND reports strictly exceed
    10% of likes. Posts a moderator already approved are immune so a
    standing report count cannot instantly re-flag them.
    """
    if moderation_status == "approved":
        return False
    reports_count = reports_count or 0
    likes_count = likes_count or 0
    return reports_count >= 5 and reports_count > likes_count * 0.10


def redeem_referral_code(code: str, new_user_id: str):
    """
    Look up a referral code and link the new account to its owner.
    Returns the referrer's userId on success, or None if the code is
    missing/unknown/self-referential — signup must never fail because of
    an invalid code, so callers should treat None as a silent no-op.
    """
    if not code:
        return None

    code_doc = firestore_db.collection("referralCodes").document(code).get()
    if not code_doc.exists:
        return None

    referrer_id = code_doc.to_dict().get("userId")
    if not referrer_id or referrer_id == new_user_id:
        return None

    # Link the referee -> referrer (idempotent), then credit the referrer +1
    # once EVER for this pair via the ledger. The deterministic refsignup id is
    # the once-only guard, so concurrent/retried /create-account calls can't
    # double-credit (the old batch had no such guard).
    _rewards_ref(new_user_id).set({"referredBy": referrer_id}, merge=True)
    _award_points(
        referrer_id,
        1,
        "referral_signup",
        f"refsignup_{referrer_id}_{new_user_id}",
        related_user_id=new_user_id,
    )
    return referrer_id


LONG_VIDEO_THRESHOLD_SECONDS = 30


def credit_post_points(user_id: str, media_type: str, duration_seconds, token_id=None) -> int:
    """
    Credit the poster for a SAVED post, at most once per UTC day PER MEDIA TYPE
    (+1 photo, +2 video >= 30s). Idempotent + logged via the ledger. Returns the
    points credited this call (the value if it landed, 0 if the daily cap was
    already hit or the post doesn't qualify).
    """
    value = post_point_value(media_type, duration_seconds)
    if value <= 0:
        return 0
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    credited = _award_points(
        user_id,
        value,
        f"post_{media_type}",
        f"post_{user_id}_{media_type}_{today}",
        token_id=token_id,
    )
    return value if credited else 0


def credit_referral_bonus(poster_id: str, points_type: str, token_id=None) -> bool:
    """
    If poster_id was referred, credit that referrer +1 (picture) / +2 (video),
    at most once per UTC calendar day per (referrer, referee) pair. Idempotent +
    logged. Returns True if credited this call. points_type is 'picture'/'video'.
    """
    referrer_id = _get_rewards(poster_id).get("referredBy")
    if not referrer_id:
        return False

    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    bonus = 2 if points_type == "video" else 1
    return _award_points(
        referrer_id,
        bonus,
        "referral_post_bonus",
        f"refbonus_{referrer_id}_{poster_id}_{today}",
        related_user_id=poster_id,
        token_id=token_id,
    )


def compute_user_id_hash(user_id: str) -> bytes:
    """Compute keccak256 hash of userId, matching Solidity's keccak256(abi.encodePacked(userId))."""
    return Web3.keccak(text=user_id)


def make_json_serializable(data):
    """
    Recursively convert HexBytes and AttributeDict objects to JSON-serializable types.
    """
    if isinstance(data, AttributeDict):
        return make_json_serializable(dict(data))
    elif isinstance(data, dict):
        return {k: make_json_serializable(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [make_json_serializable(item) for item in data]
    elif isinstance(data, HexBytes):
        return data.hex()
    elif isinstance(data, bytes):
        return data.hex()
    else:
        return data


def cancel_pending_transactions():
    """
    Cancels all pending transactions by sending 0 ETH transactions with high gas
    to yourself for each pending nonce.
    """
    confirmed_nonce = w3.eth.get_transaction_count(account.address)
    pending_nonce = w3.eth.get_transaction_count(account.address, "pending")

    if pending_nonce > confirmed_nonce:
        print(
            f"Found {pending_nonce - confirmed_nonce} pending transactions. Cancelling..."
        )

        latest_block = w3.eth.get_block("latest")
        base_fee = latest_block["baseFeePerGas"]
        # Cancellations must outbid the stuck tx's tip to replace it, so this
        # stays above get_gas_params()'s 2-gwei tip -- but 50 gwei was Sepolia
        # overkill for a 21k-gas self-transfer; 10 gwei replaces anything the
        # mint path now produces.
        max_priority_fee = w3.to_wei(10, "gwei")
        max_fee = (base_fee * 5) + max_priority_fee

        cancelled_txs = []

        for nonce in range(confirmed_nonce, pending_nonce):
            try:
                cancel_txn = {
                    "from": account.address,
                    "to": account.address,
                    "value": 0,
                    "gas": 21000,
                    "maxFeePerGas": max_fee,
                    "maxPriorityFeePerGas": max_priority_fee,
                    "nonce": nonce,
                    "chainId": w3.eth.chain_id,
                }

                signed_cancel = w3.eth.account.sign_transaction(cancel_txn, PRIVATE_KEY)
                cancel_tx_hash = w3.eth.send_raw_transaction(
                    signed_cancel.raw_transaction
                )
                cancelled_txs.append(cancel_tx_hash.hex())
                print(f"Sent cancellation for nonce {nonce}: {cancel_tx_hash.hex()}")

            except Exception as e:
                print(f"Error cancelling nonce {nonce}: {e}")

        return cancelled_txs
    else:
        print("No pending transactions to cancel.")
        return []


def analyze_image(base64_image_str):
    """
    Calls OpenAI GPT-4o Vision to perform content moderation and generate
    descriptive tags/metadata for the image in a single request.
    Returns {"flagged": bool, "reason": str, "tags": list, "description": str}
    On failure, returns safe defaults so mints are never blocked.
    """
    if not openai_client:
        print("OpenAI not configured, skipping image analysis")
        return {"flagged": False, "reason": "", "tags": [], "description": ""}

    try:
        response = openai_client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Analyze this image and respond with ONLY valid JSON (no markdown):\n"
                                "{\n"
                                '  "flagged": true/false,\n'
                                '  "reason": "if flagged, explain why (violence, nudity, hate speech, drugs), otherwise empty string",\n'
                                '  "tags": ["up to 5 descriptive tags, e.g. nature, portrait, food, urban, sunset"],\n'
                                '  "description": "one sentence describing the image content"\n'
                                "}"
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/png;base64,{base64_image_str}",
                            },
                        },
                    ],
                }
            ],
            max_tokens=250,
        )

        result_text = response.choices[0].message.content.strip()
        # Parse JSON from response (handle markdown code blocks)
        if result_text.startswith("```"):
            result_text = result_text.split("```")[1]
            if result_text.startswith("json"):
                result_text = result_text[4:]
            result_text = result_text.strip()
        result = json.loads(result_text)
        # Ensure expected fields exist
        result.setdefault("flagged", False)
        result.setdefault("reason", "")
        result.setdefault("tags", [])
        result.setdefault("description", "")
        print(f"Image analysis result: {result}")
        return result
    except Exception as e:
        print(f"Image analysis failed (allowing mint): {e}")
        return {"flagged": False, "reason": "", "tags": [], "description": ""}


def analyze_video(video_bytes):
    """
    Extracts a thumbnail and audio from a video, then sends both to OpenAI
    for content moderation and tagging (same output format as analyze_image).
    """
    if not openai_client:
        print("OpenAI not configured, skipping video analysis")
        return {"flagged": False, "reason": "", "tags": [], "description": ""}

    tmp_dir = tempfile.mkdtemp()
    try:
        input_path = os.path.join(tmp_dir, "input.mp4")
        with open(input_path, "wb") as f:
            f.write(video_bytes)

        # 1. Extract thumbnail frame at 1s
        thumbnail_bytes = None
        try:
            thumb_result = subprocess.run(
                [
                    "ffmpeg",
                    "-i",
                    input_path,
                    "-ss",
                    "1",
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "pipe:1",
                ],
                capture_output=True,
                timeout=30,
            )
            if thumb_result.returncode == 0 and thumb_result.stdout:
                thumbnail_bytes = thumb_result.stdout
        except Exception as e:
            print(f"Thumbnail extraction failed: {e}")

        if not thumbnail_bytes:
            print("Could not extract thumbnail, skipping video analysis")
            return {"flagged": False, "reason": "", "tags": [], "description": ""}

        thumbnail_b64 = base64.b64encode(thumbnail_bytes).decode("utf-8")

        # 2. Extract audio and transcribe with Whisper
        transcript = ""
        try:
            audio_path = os.path.join(tmp_dir, "audio.mp3")
            audio_result = subprocess.run(
                [
                    "ffmpeg",
                    "-i",
                    input_path,
                    "-vn",
                    "-acodec",
                    "libmp3lame",
                    "-q:a",
                    "5",
                    audio_path,
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if (
                audio_result.returncode == 0
                and os.path.exists(audio_path)
                and os.path.getsize(audio_path) > 0
            ):
                with open(audio_path, "rb") as af:
                    transcription = openai_client.audio.transcriptions.create(
                        model="whisper-1",
                        file=af,
                    )
                transcript = transcription.text.strip()
                print(f"Audio transcript: {transcript[:200]}")
        except Exception as e:
            print(f"Audio transcription failed (continuing without): {e}")

        # 3. Send thumbnail + transcript to GPT-4o Vision
        transcript_text = transcript if transcript else "No audio"
        response = openai_client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Analyze this video thumbnail and audio transcript. "
                                "Respond with ONLY valid JSON (no markdown):\n"
                                "{\n"
                                '  "flagged": true/false,\n'
                                '  "reason": "if flagged, explain why (violence, nudity, hate speech, drugs), otherwise empty string",\n'
                                '  "tags": ["up to 5 descriptive tags, e.g. nature, portrait, food, urban, sunset"],\n'
                                '  "description": "one sentence describing the video content"\n'
                                "}\n\n"
                                f"Audio transcript: {transcript_text}"
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/png;base64,{thumbnail_b64}",
                            },
                        },
                    ],
                }
            ],
            max_tokens=250,
        )

        result_text = response.choices[0].message.content.strip()
        if result_text.startswith("```"):
            result_text = result_text.split("```")[1]
            if result_text.startswith("json"):
                result_text = result_text[4:]
            result_text = result_text.strip()
        result = json.loads(result_text)
        result.setdefault("flagged", False)
        result.setdefault("reason", "")
        result.setdefault("tags", [])
        result.setdefault("description", "")
        print(f"Video analysis result: {result}")
        return result
    except Exception as e:
        print(f"Video analysis failed (allowing mint): {e}")
        return {"flagged": False, "reason": "", "tags": [], "description": ""}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def compress_image(base64_str, target_width):
    """
    Decode base64 image, resize so its WIDTH is at most target_width
    (matching Instagram's baseline, which caps images at 1080px wide),
    maintaining aspect ratio, re-encode as high-quality JPEG. Returns
    base64 string.

    Width, not height, is the governing axis: the app shows media full
    screen-width, so a portrait photo capped by height came out too narrow
    (~864px for a 4:5) and got upscaled on Retina screens. Capping width
    keeps portraits at 1080px wide (e.g. 1080x1350), matching Instagram.

    Encode settings matter as much as size: quality 92 with 4:4:4 chroma
    (subsampling=0) avoids the ringing/color-bleed on high-contrast edges
    (text, line art, logos) that quality-85 + default 4:2:0 produced.

    Pass-through: if the image already fits target_width and is a JPEG, it is
    returned untouched. The client is the authoritative compressor
    (normalizeImageForUpload downscales to 1080 and encodes once at high
    quality); re-encoding here would only add a lossy JPEG generation for no
    size or resolution gain. Oversized or non-JPEG inputs (e.g. imported PNGs,
    or the 720p IPFS derivative) still get a single clean downscale+encode.
    """
    img_data = base64.b64decode(base64_str)
    img = PILImage.open(io.BytesIO(img_data))

    if img.width <= target_width and img.format == "JPEG":
        return base64_str

    # Only downscale, never upscale
    if img.width > target_width:
        ratio = target_width / img.width
        new_height = int(img.height * ratio)
        img = img.resize((target_width, new_height), PILImage.LANCZOS)

    # Convert to RGB if needed (e.g. RGBA PNGs)
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, subsampling=0, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def compress_video(file_bytes, target_height, max_fps=30, strip_metadata=False):
    """
    Use FFmpeg to transcode video to target_height and max_fps.
    If strip_metadata is True, removes all metadata (GPS, device info, etc.).
    Returns compressed video bytes.
    """
    tmp_dir = tempfile.mkdtemp()
    input_path = os.path.join(tmp_dir, "input.mp4")
    output_path = os.path.join(tmp_dir, "output.mp4")

    try:
        with open(input_path, "wb") as f:
            f.write(file_bytes)

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            input_path,
            "-vf",
            f"scale=-2:{target_height}",
            "-r",
            str(max_fps),
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
        ]
        if strip_metadata:
            cmd += ["-map_metadata", "-1"]
        cmd.append(output_path)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            raise Exception(f"FFmpeg compression failed: {result.stderr[-500:]}")

        with open(output_path, "rb") as f:
            return f.read()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def upload_to_firebase_storage(file_bytes, filename, content_type):
    """
    Upload file bytes to GCS under hq_media/ (private bucket).
    Returns a relative media path (e.g. /media/hq_media/18.mp4).
    """
    if not gcs_bucket:
        print("GCS not configured, skipping HQ upload")
        return None

    try:
        blob_path = f"hq_media/{filename}"
        blob = gcs_bucket.blob(blob_path)
        blob.upload_from_string(file_bytes, content_type=content_type)
        # Return a relative path — the client prepends its own SERVER_URL
        media_path = f"/media/{blob_path}"
        print(f"GCS upload success: {blob_path} -> {media_path}")
        return media_path
    except Exception as e:
        print(f"GCS upload failed: {e}")
        return None


def get_video_duration_seconds(video_bytes):
    """
    Return the video's duration in seconds via ffprobe, or None if the
    duration can't be determined (corrupt/unsupported file, ffprobe
    missing, temp file creation failure, etc). Callers must treat None as
    "not long enough to qualify for the 30s+ bonus" rather than raising —
    this function must never raise past its own boundary.
    """
    tmp = None
    try:
        tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        tmp.write(video_bytes)
        tmp.close()
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                tmp.name,
            ],
            capture_output=True,
            timeout=15,
            text=True,
        )
        if result.returncode != 0 or not result.stdout.strip():
            print(f"ffprobe duration check failed: {result.stderr}")
            return None
        return float(result.stdout.strip())
    except Exception as e:
        print(f"ffprobe duration check failed: {e}")
        return None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass


def process_mint_media_item(item, media_type, is_private=False):
    """
    Compress one media item (720p for IPFS, 1080p for GCS HQ), pin the 720p
    version to Pinata, and run AI moderation on it. Returns a dict consumed
    by /mint. Raises if the Pinata upload fails; compression failures fall
    back to the original bytes (same behavior as the old single-media path).

    `item` is {"image": <base64>} for inline items, or {"raw_bytes": <bytes>}
    for items already fetched from GCS (no base64 round-trip needed).

    PUBLIC posts (is_private=False) are unchanged: the 720p derivative is pinned to
    public IPFS. PRIVATE posts skip the public IPFS pin entirely (ipfs_url is None) so
    private media never lands on a public, content-addressed network; the private media
    is served only from access-controlled cloud storage (the 1080p GCS copy) via the
    /unlock-post endpoint.
    """
    base64_data = item.get("image")
    raw_bytes = (
        item["raw_bytes"] if item.get("raw_bytes") is not None
        else base64.b64decode(base64_data)
    )

    duration_seconds = None
    if media_type == "video":
        duration_seconds = get_video_duration_seconds(raw_bytes)

    try:
        if media_type == "video":
            # 720p version for IPFS/NFT metadata (strip metadata for privacy)
            lq_bytes = compress_video(
                raw_bytes, target_height=720, max_fps=30, strip_metadata=True
            )
            lq_base64 = base64.b64encode(lq_bytes).decode("utf-8")
            # 1080p version for Firebase Storage (HQ in-app display, keep metadata)
            hq_bytes = compress_video(raw_bytes, target_height=1080, max_fps=60)
        else:
            lq_base64 = compress_image(base64_data, target_width=720)
            hq_base64 = compress_image(base64_data, target_width=1080)
            hq_bytes = base64.b64decode(hq_base64)
    except Exception as e:
        print(f"Compression failed, using original: {e}")
        # base64_data is None for raw_bytes-sourced (GCS) items — fall back to
        # encoding the original bytes instead of pinning `None` to IPFS.
        lq_base64 = (
            base64_data if base64_data is not None
            else base64.b64encode(raw_bytes).decode("utf-8")
        )
        hq_bytes = raw_bytes

    if is_private:
        # Private media is NOT published to public IPFS.
        ipfs_url, ipfs_key = None, None
        print(
            f"Private {'video' if media_type == 'video' else 'image'}: skipped public IPFS pin (GCS-only)"
        )
    else:
        ipfs_url, ipfs_key = pin_file_to_ipfs(
            lq_base64, media_type=media_type, return_key=True
        )
        print(
            f"{'Video' if media_type == 'video' else 'Image'} (720p) uploaded to IPFS: {ipfs_url}"
        )

    if media_type == "video":
        analysis = analyze_video(raw_bytes)
    else:
        analysis = analyze_image(base64_data)

    return {
        "media_type": media_type,
        "raw_bytes": raw_bytes,
        "hq_bytes": hq_bytes,
        "ipfs_url": ipfs_url,
        "ipfs_key": ipfs_key,
        "analysis": analysis,
        "duration_seconds": duration_seconds,
    }


def generate_video_thumbnail_bytes(video_bytes):
    """Extract a 480p JPEG poster frame from a video. Returns bytes or None."""
    try:
        thumb_tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        thumb_tmp.write(video_bytes)
        thumb_tmp.close()
        thumb_result = subprocess.run(
            [
                "ffmpeg", "-i", thumb_tmp.name,
                "-ss", "0", "-frames:v", "1",
                "-vf", "scale=-1:480",
                "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
            ],
            capture_output=True,
            timeout=15,
        )
        os.unlink(thumb_tmp.name)
        if thumb_result.returncode == 0 and thumb_result.stdout:
            return thumb_result.stdout
    except Exception as e:
        print(f"Video thumbnail generation failed (non-blocking): {e}")
    return None


def _ipfs_to_gateway(ipfs_url):
    """ipfs://<cid>[/path] -> https gateway URL, using the configured gateway."""
    return ipfs_url.replace("ipfs://", IPFS_GATEWAY, 1)


_filebase_client = None


def _get_filebase_client():
    """Lazily build the S3 client for Filebase (path-style addressing)."""
    global _filebase_client
    if _filebase_client is None:
        import boto3
        from botocore.config import Config

        _filebase_client = boto3.client(
            "s3",
            endpoint_url=FILEBASE_ENDPOINT,
            aws_access_key_id=FILEBASE_KEY,
            aws_secret_access_key=FILEBASE_SECRET,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
            ),
        )
    return _filebase_client


def _filebase_put(key, data, content_type):
    """
    Upload bytes to the Filebase IPFS bucket and return the resulting IPFS CID.
    Filebase surfaces the CID as object metadata (x-amz-meta-cid); boto3 exposes
    it under head_object()['Metadata']['cid']. Retries with exponential backoff
    so a transient throttle/network blip doesn't fail a mint.
    """
    client = _get_filebase_client()
    last_err = None
    for attempt in range(4):
        try:
            client.put_object(
                Bucket=FILEBASE_BUCKET, Key=key, Body=data, ContentType=content_type
            )
            head = client.head_object(Bucket=FILEBASE_BUCKET, Key=key)
            cid = (head.get("Metadata") or {}).get("cid")
            if not cid:
                # Fall back to the raw response header if the parsed key is absent.
                cid = (
                    head.get("ResponseMetadata", {})
                    .get("HTTPHeaders", {})
                    .get("x-amz-meta-cid")
                )
            if not cid:
                raise Exception("Filebase did not return a CID for the upload")
            # Return the object KEY too: Filebase (S3) deletes/unpins by key, not by
            # CID, so the key must be persisted at mint time to enable later unpin.
            return cid, key
        except Exception as e:
            last_err = e
            if attempt < 3:
                time.sleep(2 ** attempt)  # 1s, 2s, 4s
    raise Exception(f"Filebase upload failed after retries: {last_err}")


def pin_file_to_ipfs(base64_image_str, media_type="photo", return_key=False):
    """
    Upload media to IPFS via Filebase and return an ipfs:// URI. Filebase is the
    sole pinning path (enforced by the startup RuntimeError check); Pinata is
    retained only for unpinning legacy content pinned there before Filebase
    existed (see _unpin_from_pinata).

    When return_key=True, returns (ipfs_uri, provider_key) where provider_key is
    the Filebase object key (needed for later unpin). Existing callers that omit
    return_key keep receiving just the ipfs_uri string, so their behavior is
    unchanged.
    """
    file_data = base64.b64decode(base64_image_str)
    is_video = media_type == "video"
    content_type = "video/mp4" if is_video else "image/png"
    ext = "mp4" if is_video else "png"

    cid, key = _filebase_put(f"nft/{uuid.uuid4().hex}.{ext}", file_data, content_type)
    uri = f"ipfs://{cid}"
    return (uri, key) if return_key else uri


def pin_metadata_to_ipfs(
    image_ipfs_url,
    token_name,
    description="Photo minted on AuthenSnap",
    media_type="photo",
    media_items=None,
    return_key=False,
):
    """
    Build the ERC-721 metadata JSON and pin it to IPFS via Filebase. Returns the
    ipfs:// URI of the metadata JSON (the tokenURI).

    OpenSea (and other marketplaces) expect tokenURI to point to a JSON file like:
    {
      "name": "AuthenSnap #1",
      "description": "...",
      "image": "ipfs://QmImageHash"
    }

    media_items: optional list of (ipfs_url, media_type) tuples for carousel
    posts. When given, the metadata also carries a "media" array listing every
    item; "image" (and "animation_url" for a leading video) still point at the
    first item so OpenSea previews keep working.
    """
    gateway_url = _ipfs_to_gateway(image_ipfs_url)
    metadata = {
        "name": token_name,
        "description": description,
        "image": gateway_url,
    }

    if media_type == "video":
        metadata["animation_url"] = gateway_url
        metadata["media_type"] = "video"

    if media_items:
        metadata["media"] = [
            {
                "uri": _ipfs_to_gateway(item_ipfs),
                "media_type": item_type,
            }
            for (item_ipfs, item_type) in media_items
        ]

    body = json.dumps(metadata).encode("utf-8")
    cid, key = _filebase_put(
        f"nft/metadata/{uuid.uuid4().hex}.json", body, "application/json"
    )
    uri = f"ipfs://{cid}"
    return (uri, key) if return_key else uri


def _unpin_from_pinata(cid):
    """Best-effort Pinata unpin by CID. Returns True on success, False otherwise."""
    if not (PINATA_API_KEY and PINATA_SECRET_API_KEY):
        return False
    try:
        resp = requests.delete(
            f"https://api.pinata.cloud/pinning/unpin/{cid}",
            headers=_pinata_headers(),
            timeout=15,
        )
        return resp.status_code in (200, 204)
    except Exception as e:
        print(f"[unpin] Pinata unpin {cid} failed: {e}")
        return False


def _extract_cid(ipfs_url):
    """ipfs://<cid>[/...] or a gateway URL -> bare CID string, or None."""
    if not ipfs_url or not isinstance(ipfs_url, str):
        return None
    s = ipfs_url
    if s.startswith("ipfs://"):
        s = s[len("ipfs://"):]
    elif "/ipfs/" in s:
        s = s.split("/ipfs/", 1)[1]
    else:
        return None
    return (s.split("/", 1)[0].split("?", 1)[0]) or None


# CIDs are base58/base32 strings (no "/", "?", etc); this is intentionally loose
# (it doesn't validate CIDv0 vs CIDv1 structure) and exists only to reject
# obviously-malformed path segments before they reach Firestore/the gateway.
CID_PATTERN = re.compile(r"^[A-Za-z0-9]{10,128}$")

# In-memory cache of the `blockedCids` collection's document IDs (one doc per
# blocked CID, keyed by CID). Refreshed at most once per TTL so that serving
# /ipfs/<cid> doesn't do a Firestore read on every single image load.
_BLOCKED_CIDS_CACHE_TTL_SECONDS = 60
_blocked_cids_cache = set()
_blocked_cids_cache_loaded_at = 0.0


def _get_blocked_cids():
    """
    Returns the set of currently-blocked CIDs, refreshing from Firestore's
    `blockedCids` collection when the in-memory cache is older than
    _BLOCKED_CIDS_CACHE_TTL_SECONDS.

    On any Firestore error, logs it and returns the stale cached set (empty if
    nothing has ever loaded successfully) instead of raising. This is an
    intentional fail-open: briefly under-blocking (serving a CID that was just
    blocked) is a far smaller problem than 500ing every single image load in
    the app because Firestore hiccuped.
    """
    global _blocked_cids_cache, _blocked_cids_cache_loaded_at
    now = time.time()
    if now - _blocked_cids_cache_loaded_at < _BLOCKED_CIDS_CACHE_TTL_SECONDS:
        return _blocked_cids_cache
    if not firestore_db:
        return _blocked_cids_cache
    try:
        docs = firestore_db.collection("blockedCids").stream()
        _blocked_cids_cache = {d.id for d in docs}
        _blocked_cids_cache_loaded_at = now
    except Exception as e:
        print(f"[blocklist] Failed to refresh blockedCids cache: {e}")
    return _blocked_cids_cache


def _is_cid_blocked(cid):
    """Whether `cid` is in the (possibly briefly stale) blockedCids cache."""
    return cid in _get_blocked_cids()


def _invalidate_blocked_cids_cache():
    """Forces the next _get_blocked_cids() call to re-query Firestore. Call
    this after any write to the blockedCids collection so a block/unblock is
    reflected immediately rather than waiting out the TTL."""
    global _blocked_cids_cache_loaded_at
    _blocked_cids_cache_loaded_at = 0.0


def unpin_post_media(post_data):
    """
    Best-effort removal of a post's pinned IPFS content when the post is deleted.

    - Filebase (primary): delete the stored object keys (Filebase deletes by KEY, so the
      keys were persisted at mint time as `_ipfsKeys`). Only posts minted after that
      change carry keys; older posts have none and are left untouched.
    - Pinata (fallback/legacy): unpin any public CIDs by CID (harmless if not pinned
      there).

    Never raises. Because IPFS is distributed and content-addressed, deletion cannot be
    guaranteed even after unpinning our own copies (documented in the Privacy Policy §7/§12
    and Terms §11). Private posts hold no public media on IPFS, so only their placeholder
    metadata object (if any) is removed.
    """
    if not isinstance(post_data, dict):
        return
    # 1. Filebase object keys (media + metadata) minted after the unpin change.
    keys = post_data.get("_ipfsKeys") or []
    if keys and FILEBASE_ENABLED:
        try:
            client = _get_filebase_client()
            for key in keys:
                try:
                    client.delete_object(Bucket=FILEBASE_BUCKET, Key=key)
                    print(f"[unpin] Filebase deleted {key}")
                except Exception as e:
                    print(f"[unpin] Filebase delete {key} failed: {e}")
        except Exception as e:
            print(f"[unpin] Filebase client error: {e}")
    # 2. Pinata unpin by CID for any public media URLs (private posts store "" -> skipped).
    urls = [post_data.get("ipfsUrl", "")]
    for m in (post_data.get("media") or []):
        urls.append(m.get("ipfsUrl", ""))
    for u in urls:
        cid = _extract_cid(u)
        if cid:
            _unpin_from_pinata(cid)


def resolve_image_from_token_uri(token_uri):
    """
    If tokenURI points to a JSON metadata file, fetch it and extract the image URL.
    If it points directly to an image (legacy), return as-is.
    """
    try:
        if token_uri.startswith("ipfs://"):
            fetch_url = "https://ipfs.io/ipfs/" + token_uri[7:]
        elif token_uri.startswith("http"):
            fetch_url = token_uri
        else:
            return token_uri

        resp = requests.get(fetch_url, timeout=10)
        if resp.status_code == 200:
            content_type = resp.headers.get("Content-Type", "")
            if "json" in content_type or resp.text.strip().startswith("{"):
                metadata = resp.json()
                return metadata.get("image", token_uri)
        return token_uri
    except Exception:
        return token_uri


def extract_token_id_from_receipt(receipt, contract):
    """
    Extract the tokenId from the Transfer event in the transaction receipt.
    """
    transfer_event = contract.events.Transfer()
    logs = transfer_event.process_receipt(receipt)

    if logs:
        token_id = int(logs[0]["args"]["tokenId"])
        return token_id
    else:
        raise Exception("No Transfer event found in receipt")


def extract_virtual_mint_token_id(receipt, contract):
    """
    Extract the tokenId from the VirtualMint event in the transaction receipt.
    """
    virtual_mint_event = contract.events.VirtualMint()
    logs = virtual_mint_event.process_receipt(receipt)

    if logs:
        token_id = int(logs[0]["args"]["tokenId"])
        return token_id
    else:
        raise Exception("No VirtualMint event found in receipt")


def get_gas_params():
    """Get EIP-1559 gas parameters: a modest tip plus a 5x-base-fee cap.

    The cap matters beyond what a tx actually pays: nodes reject a tx unless
    the sender balance covers gas_limit * maxFeePerGas up front. The previous
    600-gwei floor made a ~1.7M-gas mint demand a >1 ETH reserve and bounced
    mints with -32003 "insufficient funds" on a well-funded wallet, and the
    30-gwei tip burned ~0.04 ETH per mint on a near-zero-base-fee Sepolia.
    base_fee * 5 still adapts automatically if the network spikes.

    Returns (max_fee, max_priority_fee, base_fee). `base_fee` is returned
    alongside the (possibly floor-clamped) `max_fee` because the gas-abuse
    circuit breaker (rate_limiting.check_gas_price_pause) needs the real
    expected price -- base_fee + tip -- not the capped ceiling, to decide
    whether today's network conditions warrant pausing non-essential mints.
    """
    latest_block = w3.eth.get_block("latest")
    base_fee = latest_block["baseFeePerGas"]
    max_priority_fee = w3.to_wei(2, "gwei")
    max_fee = (base_fee * 5) + max_priority_fee
    min_max_fee = w3.to_wei(40, "gwei")
    max_fee = max(max_fee, min_max_fee)
    return max_fee, max_priority_fee, base_fee


def get_nonce():
    """Get nonce, cancelling pending transactions if needed."""
    confirmed_nonce = w3.eth.get_transaction_count(account.address)
    pending_nonce = w3.eth.get_transaction_count(account.address, "pending")

    if pending_nonce > confirmed_nonce:
        print(
            f"WARNING: {pending_nonce - confirmed_nonce} pending transactions detected!"
        )
        cancel_pending_transactions()
        import time

        time.sleep(5)
        return w3.eth.get_transaction_count(account.address, "pending")
    return pending_nonce


def send_transaction(txn):
    """Sign, send, and wait for a transaction. Returns (tx_hash, receipt)."""
    signed_txn = w3.eth.account.sign_transaction(txn, PRIVATE_KEY)
    tx_hash = w3.eth.send_raw_transaction(signed_txn.raw_transaction)
    print(f"Transaction sent: https://sepolia.etherscan.io/tx/{tx_hash.hex()}")
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
    print(f"Transaction mined in block {receipt['blockNumber']}")
    return tx_hash, receipt


# One server account signs every transaction (regular mints, burns, background
# story mints), so nonce management must be serialized. The lock must be held
# through mining (not just nonce-fetch -> sign -> send): get_nonce() CANCELS any
# pending unmined transactions it sees, so a second caller entering before the
# first tx mines would cancel the first tx.
tx_lock = threading.Lock()

# /sync-token-balance computes its mint amount from a read of the LIVE
# on-chain balance, so the read->delta->mint sequence must be serialized
# against itself: two concurrent syncs for the same user would otherwise both
# read the same stale balance, both compute the same delta, and double-mint
# it. tx_lock can't cover this (send_contract_transaction acquires it only
# AFTER the balance was read). Coarse single lock is fine for a 5/day admin
# route; always acquired BEFORE tx_lock, never the reverse (no deadlock).
sync_balance_lock = threading.Lock()


def send_contract_transaction(fn_call, gas_limit, essential: bool = False):
    """
    Thread-safe get_nonce() + build_transaction + send_transaction for a bound
    contract function (e.g. contract.functions.mintToVirtual(hash, uri)).
    Returns (tx_hash, receipt). Raises on failure, like send_transaction.

    `gas_limit` is treated as a FLOOR. We estimate the real gas cost on-chain and
    use max(estimate * buffer, gas_limit). The hardcoded floors used to be sent
    verbatim, so when a function's real cost grew past them (e.g. mintToVirtual
    now needs ~1.5M gas vs the old 500k floor) the tx ran out of gas and reverted
    with status 0 and no logs -- which surfaced downstream as misleading errors
    like "No VirtualMint event found in receipt".

    If the node's estimate_gas call itself fails, this now RAISES instead of
    falling back to sending at the floor gas limit: an unestimatable call is
    almost always a guaranteed on-chain revert, and the old fallback burned
    real ETH sending it anyway (see GAS_ABUSE_AUDIT-2026-11-25 finding #7 --
    10 historical out-of-gas reverts from stale floors).

    Before anything else, this enforces the global gas-abuse circuit breaker
    (rate_limiting.py): refuses to send (raising
    rate_limiting.CircuitBreakerTripped) if today's recorded ETH spend has
    hit the daily budget, if the signer's balance is critically low, or --
    for non-essential calls only -- if the current gas price is above the
    pause threshold. Pass `essential=True` only for user-facing post mints
    (run_mint_pipeline) and account-deletion burns; every other caller
    (story mints, stitch, remint, toggle, exports, sync) stays non-essential
    and is the first thing paused under stress.
    """
    with tx_lock:
        rate_limiting.check_global_budget(firestore_db)
        rate_limiting.check_balance_thresholds(
            lambda: w3.eth.get_balance(account.address), essential
        )

        nonce = get_nonce()
        max_fee, max_priority_fee, base_fee = get_gas_params()
        rate_limiting.check_gas_price_pause(base_fee + max_priority_fee, essential)

        # Estimate real gas and add a 30% buffer. A failed estimate is no
        # longer sent at the floor gas limit -- see docstring above.
        try:
            estimated = fn_call.estimate_gas({"from": account.address})
        except Exception as e:
            print(f"  gas estimate failed, refusing to send: {e}")
            raise Exception(f"Refusing to send: gas estimation failed ({e})")
        gas = max(int(estimated * 1.3), gas_limit)
        print(f"  estimated gas: {estimated} -> using {gas} (floor {gas_limit})")

        print(f"Building transaction with nonce: {nonce}")
        print(f"  max_fee: {w3.from_wei(max_fee, 'gwei'):.2f} gwei")
        print(f"  max_priority_fee: {w3.from_wei(max_priority_fee, 'gwei'):.2f} gwei")
        txn = fn_call.build_transaction(
            {
                "chainId": w3.eth.chain_id,
                "gas": gas,
                "maxFeePerGas": max_fee,
                "maxPriorityFeePerGas": max_priority_fee,
                "nonce": nonce,
            }
        )
        tx_hash, receipt = send_transaction(txn)
        rate_limiting.record_gas_spend(
            firestore_db, receipt.get("gasUsed"), receipt.get("effectiveGasPrice")
        )
        return tx_hash, receipt


@app.route("/tokens/<wallet_address>", methods=["GET"])
def get_tokens(wallet_address):
    """
    GET endpoint that takes a wallet address in the URL and returns all token data
    (tokenId and tokenURI) for tokens owned by that wallet.
    """
    try:
        checksum_address = Web3.to_checksum_address(wallet_address)
    except Exception as e:
        print(e)
        return jsonify({"error": "Invalid wallet address format"}), 400

    try:
        balance = contract.functions.balanceOf(checksum_address).call()
    except Exception as e:
        print(e)
        return jsonify({"error": f"Error fetching balance: {e}"}), 500

    tokens = []
    for i in range(balance):
        try:
            token_id = contract.functions.tokenOfOwnerByIndex(
                checksum_address, i
            ).call()
            uri = contract.functions.tokenURI(token_id).call()
            image_url = resolve_image_from_token_uri(uri)
            tokens.append(
                {"tokenId": int(token_id), "tokenURI": image_url, "metadataURI": uri}
            )
        except Exception as e:
            print(e)
            continue

    return jsonify({"wallet": checksum_address, "tokens": tokens})


@app.route("/tokens/virtual/<user_id>", methods=["GET"])
def get_virtual_tokens(user_id):
    """
    GET endpoint that returns all tokens in a user's virtual wallet.
    """
    try:
        user_id_hash = compute_user_id_hash(user_id)
        token_ids = contract.functions.getVirtualTokens(user_id_hash).call()

        tokens = []
        for token_id in token_ids:
            try:
                uri = contract.functions.tokenURI(int(token_id)).call()
                image_url = resolve_image_from_token_uri(uri)
                tokens.append(
                    {
                        "tokenId": int(token_id),
                        "tokenURI": image_url,
                        "metadataURI": uri,
                    }
                )
            except Exception as e:
                print(f"Error fetching URI for token {token_id}: {e}")
                continue

        return jsonify(
            {
                "userId": user_id,
                "virtualBalance": len(tokens),
                "tokens": tokens,
            }
        )
    except Exception as e:
        print(e)
        return jsonify({"error": f"Error fetching virtual tokens: {e}"}), 500


@app.route("/cancel-pending", methods=["POST"])
def cancel_pending():
    """
    Endpoint to manually cancel all pending transactions.
    Admin-only: sends real (0-value, gas-costing) transactions, so it is gated
    behind the same X-Cleanup-Secret used by the other maintenance endpoints.
    """
    if not CLEANUP_SECRET or request.headers.get("X-Cleanup-Secret") != CLEANUP_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    try:
        cancelled = cancel_pending_transactions()
        return jsonify(
            {
                "success": True,
                "cancelled_transactions": cancelled,
                "count": len(cancelled),
            }
        )
    except Exception as e:
        print(e)
        return jsonify({"error": f"Error cancelling transactions: {e}"}), 500


class MintError(Exception):
    """Raised by run_mint_pipeline on failure. Carries tx_hash when a mint
    transaction was sent but confirmation failed, so callers can surface it."""

    def __init__(self, message, tx_hash=None):
        super().__init__(message)
        self.tx_hash = tx_hash


# Uploader-facing message for ANY CSAM screening failure (known match, or a
# provider error under CSAM_FAIL_MODE=closed). Deliberately indistinguishable
# from every other mint failure -- tipping off a subject can constitute
# obstruction and invites evasion (spec Sec 5). Never append provider/verdict
# detail to this string.
CSAM_GENERIC_UPLOAD_ERROR = "This upload couldn't be processed."


def _csam_screen_mint_item(item, index, user_id):
    """Screen one raw mint item for CSAM BEFORE compression/IPFS pin/mint.
    `item` is the same {"image": b64} | {"raw_bytes": bytes} shape
    process_mint_media_item accepts. Raises MintError (generic message) on a
    known match, or on a provider error when CSAM_FAIL_MODE=closed. Returns
    the list (0 or 1) of pending-ticket ids written, for the caller to patch
    with `tokenId` once minting succeeds.

    No-op when csam_screening.CSAM_SCREEN_PROVIDER == "disabled" (the
    default): the `is_enabled()` check below returns immediately, before even
    base64-decoding the item -- items can carry up to 150MB of video, so a
    redundant decode (process_mint_media_item decodes again right after this
    returns) is not a cost worth paying just to hand the bytes to a no-op.
    """
    if not csam_screening.is_enabled():
        return []

    try:
        raw_bytes = item.get("raw_bytes")
        if raw_bytes is None:
            raw_bytes = base64.b64decode(item["image"])
        media_type = item["mediaType"]
        content_type = "video/mp4" if media_type == "video" else "image/jpeg"
        context = {"uid": user_id, "source": "mint", "itemIndex": index}

        screen_fn = (
            csam_screening.screen_video_bytes
            if media_type == "video"
            else csam_screening.screen_image_bytes
        )
        result = screen_fn(
            raw_bytes, content_type, context,
            gcs_bucket=gcs_bucket, sign_url_fn=_csam_sign_url,
        )
    except Exception as e:
        # A decode/setup failure here (e.g. malformed base64) is NOT a CSAM
        # verdict -- surface it the same way step 1 (process_mint_media_item)
        # would have, rather than letting it escape as a raw, unhandled
        # exception. Deliberately outside the verdict-handling below so a
        # real "known_match" MintError can never be caught and reworded here.
        print(f"[csam] screening item {index} raised a non-CSAM error: {e}")
        raise MintError(f"Error uploading item {index} to IPFS: {e}")

    if result.verdict == "known_match":
        csam_screening.handle_match(
            firestore_db, gcs_client, raw_bytes, content_type, result, context,
            send_admin_alert_fn=_csam_notify_admins,
        )
        raise MintError(CSAM_GENERIC_UPLOAD_ERROR)
    if result.verdict == "error":
        if csam_screening.should_fail_closed():
            print(f"[csam] mint item {index} screen error, failing CLOSED: {result.provider_ref}")
            raise MintError(CSAM_GENERIC_UPLOAD_ERROR)
        print(f"[csam][CRITICAL] mint item {index} screen error, failing OPEN (proceeding): {result.provider_ref}")
        return []
    if result.verdict == "pending":
        ticket_id = csam_screening.write_pending_ticket(firestore_db, result, context)
        return [ticket_id] if ticket_id else []
    return []  # "clear"


def run_mint_pipeline(items_in, user_id, wallet_address, is_private, is_carousel):
    """
    Core mint: screen+compress+pin+moderate each item, pin metadata, mint
    on-chain, upload HQ media. Returns the response_data dict. Raises
    MintError on failure.

    Does NOT create the Firestore post or credit points — callers own that:
    the sync /mint keeps the legacy client-driven savePost; the async worker
    (/mint/process) does it server-side via save_post_server + _credit_post.
    """
    # 0. CSAM pre-screen every item BEFORE any compression/publish/pin/mint
    #    (see docs/specs/2026-10-09-csam-screening-quarantine-report-design.md).
    pending_ticket_ids = []
    for index, item in enumerate(items_in):
        pending_ticket_ids.extend(_csam_screen_mint_item(item, index, user_id))

    # 1. Compress + pin to IPFS + moderate every item (order preserved)
    processed = []
    for index, item in enumerate(items_in):
        try:
            processed.append(
                process_mint_media_item(item, item["mediaType"], is_private)
            )
        except Exception as e:
            print(f"Item {index} IPFS upload failed: {e}")
            raise MintError(f"Error uploading item {index} to IPFS: {e}")

    primary = processed[0]
    media_type = primary["media_type"]

    # 1c. Combine per-item AI analysis: flagged if ANY item flags.
    flagged_analyses = [p["analysis"] for p in processed if p["analysis"].get("flagged")]
    all_tags = []
    for p in processed:
        for tag in p["analysis"].get("tags", []):
            if tag not in all_tags:
                all_tags.append(tag)
    analysis = {
        "flagged": bool(flagged_analyses),
        "reason": flagged_analyses[0].get("reason", "") if flagged_analyses else "",
        "tags": all_tags[:5],
        "description": primary["analysis"].get("description", ""),
    }

    # 2. Create + pin ERC-721 metadata JSON
    try:
        token_name = "AuthenSnap Video" if media_type == "video" else "AuthenSnap Photo"
        if is_private:
            # Private posts must NOT expose their media in the PUBLIC on-chain metadata.
            # Mint with a neutral placeholder image; the real media stays in GCS and is
            # served via /unlock-post to the owner/followers only.
            metadata_ipfs_url, metadata_key = pin_metadata_to_ipfs(
                PRIVATE_POST_PLACEHOLDER_IMAGE,
                token_name,
                media_type=media_type,
                return_key=True,
            )
        else:
            metadata_ipfs_url, metadata_key = pin_metadata_to_ipfs(
                primary["ipfs_url"],
                token_name,
                media_type=media_type,
                media_items=(
                    [(p["ipfs_url"], p["media_type"]) for p in processed]
                    if is_carousel
                    else None
                ),
                return_key=True,
            )
        print(f"Metadata uploaded to IPFS: {metadata_ipfs_url}")
    except Exception as e:
        print(e)
        raise MintError(f"Error uploading metadata to IPFS: {e}")

    # 3. Build + send the mint transaction
    try:
        if user_id:
            user_id_hash = compute_user_id_hash(user_id)
            mint_fn = contract.functions.mintToVirtual(user_id_hash, metadata_ipfs_url)
        else:
            recipient = Web3.to_checksum_address(wallet_address)
            mint_fn = contract.get_function_by_signature("mint(address,string)")
            mint_fn = mint_fn(recipient, metadata_ipfs_url)
    except Exception as e:
        print(e)
        raise MintError(f"Error building transaction: {e}")

    try:
        # Essential: this is the user-facing post-mint path (shared by /mint,
        # /mint/async, and the /mint/process worker) -- see
        # send_contract_transaction's docstring for what `essential` gates.
        tx_hash, receipt = send_contract_transaction(mint_fn, 500000, essential=True)
        if user_id:
            token_id = extract_virtual_mint_token_id(receipt, contract)
        else:
            token_id = extract_token_id_from_receipt(receipt, contract)
    except rate_limiting.CircuitBreakerTripped:
        # Let the circuit breaker's own exception type propagate so callers
        # (the /mint, /mint/async, /mint/process routes) can translate it to
        # a 503 instead of the generic 500 MintError below reports.
        raise
    except Exception as e:
        print(f"Error details: {e}")
        raise MintError(str(e), tx_hash=tx_hash.hex() if "tx_hash" in locals() else None)

    # Any CSAM screening ticket(s) written in step 0 were created before a
    # tokenId existed; now that minting succeeded, attach it so the /csam/sweep
    # reconcile job can locate (and if needed take down) this exact post.
    for ticket_id in pending_ticket_ids:
        csam_screening.attach_ticket_linkage(firestore_db, ticket_id, tokenId=str(token_id))

    # Record the server-computed point value keyed by tokenId (legacy claim flow).
    if user_id and firestore_db:
        try:
            firestore_db.collection("mintResults").document(str(token_id)).set(
                {
                    "userId": user_id,
                    "mediaType": media_type,
                    "durationSeconds": primary["duration_seconds"],
                    "pointValue": post_point_value(media_type, primary["duration_seconds"]),
                    "createdAt": datetime.now(timezone.utc),
                }
            )
        except Exception as e:
            print(f"mintResults write failed (non-blocking): {e}")

    # Upload 1080p HQ versions + video thumbnails (now that we have tokenId).
    media_items_out = []
    for index, p in enumerate(processed):
        base_name = f"{token_id}_{index}" if is_carousel else f"{token_id}"
        if p["media_type"] == "video":
            ext, content_type = "mp4", "video/mp4"
        else:
            ext, content_type = "jpg", "image/jpeg"

        item_hq_url = upload_to_firebase_storage(
            p["hq_bytes"], f"{base_name}.{ext}", content_type
        )
        if item_hq_url:
            print(f"HQ media (1080p) uploaded to Firebase Storage: {item_hq_url}")

        item_thumb_url = None
        if p["media_type"] == "video":
            thumb_bytes = generate_video_thumbnail_bytes(p["raw_bytes"])
            if thumb_bytes:
                item_thumb_url = upload_to_firebase_storage(
                    thumb_bytes, f"{base_name}_thumb.jpg", "image/jpeg"
                )
                if item_thumb_url:
                    print(f"Video thumbnail uploaded: {item_thumb_url}")

        # Private posts have NO public IPFS URL (media is GCS-only): store an empty
        # ipfs_uri and Fernet-encrypt the GCS HQ URL — that encrypted reference is what
        # /unlock-post decrypts for the owner/followers. Public posts are unchanged.
        if is_private:
            item_ipfs = ""
            if item_hq_url:
                item_hq_url = encrypt_url(item_hq_url)
        else:
            item_ipfs = p["ipfs_url"]

        media_items_out.append(
            {
                "ipfs_uri": item_ipfs,
                "hqMediaUrl": item_hq_url,
                "thumbnailUrl": item_thumb_url,
                "mediaType": p["media_type"],
            }
        )

    first = media_items_out[0]
    response_data = {
        "transaction_hash": tx_hash.hex(),
        "token_id": token_id,
        "ipfs_uri": first["ipfs_uri"],
        "metadata_uri": metadata_ipfs_url,
        "mediaType": media_type,
        "isPrivate": is_private,
        "flagged": analysis["flagged"],
        "flag_reason": analysis["reason"],
        "tags": analysis["tags"],
        "description": analysis["description"],
        "media_items": media_items_out,
        "mediaCount": len(media_items_out),
        "receipt": make_json_serializable(receipt),
        # Extra (harmless to old clients): the async worker uses these to credit.
        "duration_seconds": primary["duration_seconds"],
    }
    if first["hqMediaUrl"]:
        response_data["hqMediaUrl"] = first["hqMediaUrl"]
    if first["thumbnailUrl"]:
        response_data["thumbnailUrl"] = first["thumbnailUrl"]
    if user_id:
        response_data["user_id"] = user_id
    else:
        response_data["wallet_address"] = Web3.to_checksum_address(wallet_address)

    # Filebase object keys for the pinned media + metadata, persisted so a later delete
    # can unpin them (Filebase deletes by key, not CID). Empty for private media (never
    # pinned) and for the Pinata path (unpinned by CID instead). Only posts minted after
    # this change carry keys; older posts have none and are left untouched on delete.
    ipfs_keys = [p["ipfs_key"] for p in processed if p.get("ipfs_key")]
    if metadata_key:
        ipfs_keys.append(metadata_key)
    if ipfs_keys:
        response_data["_ipfs_keys"] = ipfs_keys
    return response_data


def _user_email(user_id: str) -> str:
    try:
        doc = firestore_db.collection("users").document(user_id).get()
        if doc.exists and doc.to_dict().get("email"):
            return doc.to_dict()["email"]
    except Exception:
        pass
    try:
        return firebase_auth.get_user(user_id).email or ""
    except Exception:
        return ""


def _normalize_collect_price(value):
    """Whole VW, at least 1 (the flat 0.5 platform cut must always fit)."""
    try:
        return max(1, int(round(float(value))))
    except (TypeError, ValueError):
        return DEFAULT_COLLECT_PRICE


def save_post_server(
    token_id,
    response_data,
    user_id,
    is_private,
    caption,
    circle_slug,
    collect_enabled=True,
    collect_price=None,
):
    """Server-side equivalent of the client savePost — writes /posts/{token_id}
    with the same schema, so the async flow doesn't depend on the client staying
    alive to create the post."""
    if not firestore_db:
        return
    media_items = response_data.get("media_items", [])
    post = {
        "tokenId": token_id,
        "walletAddress": "",
        "ipfsUrl": response_data.get("ipfs_uri", ""),
        "userId": user_id,
        "userEmail": _user_email(user_id),
        "createdAt": SERVER_TIMESTAMP,
        "transactionHash": response_data.get("transaction_hash", ""),
        "likesCount": 0,
        "commentsCount": 0,
        "mediaType": response_data.get("mediaType", "photo"),
        "isPrivate": bool(is_private),
        "collectEnabled": bool(collect_enabled),
        "collectPrice": _normalize_collect_price(
            collect_price if collect_price is not None else DEFAULT_COLLECT_PRICE
        ),
        "rankScore": 0.354,
        "flagged": bool(response_data.get("flagged")),
        # Non-custodial rebuild: distinguishes posts created under the new
        # flow from pre-migration posts, which get custodyEra="legacy" via
        # migrate_noncustodial.py's backfill.
        "custodyEra": "noncustodial",
        # Provenance: the contract/chain this token currently lives on. NEW
        # posts never set legacy/legacyContract/legacyChainId -- those are
        # written only by the V1->V2 migration script (migration_lib) for
        # posts it actually migrates.
        "contractAddress": POST_CONTRACT_ADDRESS,
        "chainId": POST_CHAIN_ID,
    }
    if response_data.get("hqMediaUrl"):
        post["hqMediaUrl"] = response_data["hqMediaUrl"]
    if response_data.get("thumbnailUrl"):
        post["thumbnailUrl"] = response_data["thumbnailUrl"]
    if response_data.get("_ipfs_keys"):
        # Filebase object keys for best-effort unpin on delete (see run_mint_pipeline).
        post["_ipfsKeys"] = response_data["_ipfs_keys"]
    if caption:
        post["caption"] = caption
    if circle_slug:
        post["circleSlug"] = circle_slug
    if len(media_items) > 1:
        post["media"] = [
            {
                "ipfsUrl": m.get("ipfs_uri", ""),
                "mediaType": m.get("mediaType", "photo"),
                **({"hqMediaUrl": m["hqMediaUrl"]} if m.get("hqMediaUrl") else {}),
                **({"thumbnailUrl": m["thumbnailUrl"]} if m.get("thumbnailUrl") else {}),
            }
            for m in media_items
        ]
        post["mediaCount"] = len(media_items)
    if response_data.get("flagged"):
        post["flagReason"] = response_data.get("flag_reason", "")
        post["flaggedAt"] = SERVER_TIMESTAMP
        post["flagSource"] = "ai"
        post["moderationStatus"] = "pending"
    if response_data.get("tags"):
        post["tags"] = response_data["tags"]
    if response_data.get("description"):
        post["description"] = response_data["description"]
    firestore_db.collection("posts").document(str(token_id)).set(post)


def _credit_post(user_id, response_data):
    """Credit the poster + their referrer for a saved post (daily-capped,
    idempotent, ledgered). Non-blocking."""
    token_id = response_data.get("token_id")
    media_type = response_data.get("mediaType", "photo")
    duration = response_data.get("duration_seconds")
    try:
        earned = credit_post_points(user_id, media_type, duration, token_id)
        if earned > 0:
            credit_referral_bonus(
                user_id, "video" if media_type == "video" else "picture", token_id
            )
    except Exception as e:
        print(f"points crediting failed (non-blocking): {e}")


def _stash_mint_upload(job_id, index, b64):
    gcs_bucket.blob(f"mint_uploads/{job_id}/{index}").upload_from_string(
        b64, content_type="text/plain"
    )


def _read_mint_upload(job_id, index):
    return gcs_bucket.blob(f"mint_uploads/{job_id}/{index}").download_as_text()


def _cleanup_mint_upload(job_id):
    try:
        for blob in gcs_client.list_blobs(
            GCS_BUCKET_NAME, prefix=f"mint_uploads/{job_id}/"
        ):
            blob.delete()
    except Exception as e:
        print(f"mint upload cleanup failed (non-blocking): {e}")


def enqueue_mint_job(job_id):
    from google.cloud import tasks_v2

    client = _get_tasks_client()
    parent = client.queue_path(TASKS_PROJECT, TASKS_LOCATION, TASKS_QUEUE)
    task = {
        "http_request": {
            "http_method": tasks_v2.HttpMethod.POST,
            "url": TASKS_TARGET_URL,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"jobId": job_id}).encode(),
            "oidc_token": {
                "service_account_email": TASKS_INVOKER_SA_EMAIL,
                "audience": TASKS_TARGET_URL,
            },
        }
    }
    client.create_task(request={"parent": parent, "task": task})


def verify_mint_worker(req) -> bool:
    """Only Cloud Tasks (or a local caller with the shared secret) may hit
    /mint/process. Accept a matching X-Mint-Secret, or a valid OIDC token minted
    for the invoker service account."""
    if MINT_WORKER_SECRET and req.headers.get("X-Mint-Secret") == MINT_WORKER_SECRET:
        return True
    auth_header = req.headers.get("Authorization", "")
    if auth_header.startswith("Bearer ") and TASKS_INVOKER_SA_EMAIL and TASKS_TARGET_URL:
        token = auth_header.split("Bearer ", 1)[1]
        try:
            from google.oauth2 import id_token as google_id_token
            from google.auth.transport import requests as google_requests

            claims = google_id_token.verify_oauth2_token(
                token, google_requests.Request(), audience=TASKS_TARGET_URL
            )
            if claims.get("email") == TASKS_INVOKER_SA_EMAIL and claims.get(
                "email_verified"
            ):
                return True
        except Exception as e:
            print(f"OIDC verify failed: {e}")
    return False


def mint_upload_object_path(upload_id, index):
    return f"mint_uploads/{upload_id}/{index}.mp4"

def story_object_path(user_id, story_id):
    return f"stories/{user_id}/{story_id}.mp4"

def stitch_object_path(stitch_id, index):
    return f"stitch_uploads/{stitch_id}/{index}.mp4"

def content_length_range_header(max_bytes):
    return {"X-Goog-Content-Length-Range": f"0,{max_bytes}"}

def validate_upload_url_request(data, uid, max_bytes):
    user_id = data.get("userId")
    if not user_id or uid != user_id:
        return "Missing or invalid authorization token", 401
    if data.get("contentType") != "video/mp4":
        return "contentType must be video/mp4", 400
    try:
        size = int(data.get("size", 0))
    except (TypeError, ValueError):
        return "size must be an integer", 400
    if size <= 0:
        return "size must be a positive integer", 400
    if size > max_bytes:
        return f"Video too large (max {max_bytes} bytes)", 413
    return None, 200

def _normalize_mint_items(data):
    """Turn either request shape into an ordered [{image, mediaType, source}]
    list, or raise ValueError with a client-facing message. `source` is
    'inline' (base64 in `image`) or 'gcs' (bytes already uploaded; image None)."""
    def _one(m):
        if not isinstance(m, dict):
            raise ValueError("Each media item must be an object")
        item_type = m.get("mediaType", "photo")
        if item_type not in ("photo", "video"):
            raise ValueError(f"Invalid mediaType: {item_type}")
        if m.get("source") == "gcs":
            return {"image": None, "mediaType": item_type, "source": "gcs"}
        if "image" not in m:
            raise ValueError("Each media item needs an image field")
        return {"image": m["image"], "mediaType": item_type, "source": "inline"}

    if "media" in data:
        media_param = data["media"]
        if not isinstance(media_param, list) or not (1 <= len(media_param) <= 10):
            raise ValueError("media must be a list of 1-10 items")
        return [_one(m) for m in media_param], True
    if data.get("source") == "gcs":
        return [{"image": None, "mediaType": data.get("mediaType", "video"), "source": "gcs"}], False
    return [{"image": data["image"], "mediaType": data.get("mediaType", "photo"), "source": "inline"}], False


@app.route("/mint", methods=["POST"])
def mint_nft():
    """
    POST endpoint that mints ONE NFT for one post.

    Accepts EITHER the legacy single-media body:
      { image: <base64>, userId, mediaType, isPrivate }
    OR the carousel body (1-10 items, one token for all of them):
      { media: [{ image: <base64>, mediaType: 'photo'|'video' }, ...],
        userId, isPrivate }

    Requires a verified Firebase ID token for `userId` (see _require_uid-style
    check below). The legacy anonymous `walletAddress`-only mint path has
    been REMOVED (GAS_ABUSE_AUDIT-2026-11-25 finding #1: it was the only
    unauthenticated gas-spending endpoint in the system, and no client has
    called it -- glass_mobile only ever posts userId-authenticated bodies to
    /mint/async). A `walletAddress`-only body (no `userId`) now gets a 401.

    Every item is compressed (720p IPFS / 1080p GCS HQ), pinned, and moderated;
    the post is flagged if ANY item flags. Response keeps the legacy fields
    (populated from item 0) and adds media_items / mediaCount.
    """
    data = request.get_json()
    if not data or ("image" not in data and "media" not in data):
        return jsonify({"error": "Missing image or media in request body"}), 400

    user_id = data.get("userId")
    is_private = data.get("isPrivate", False)

    # Normalize both request shapes into an ordered list of {image, mediaType}.
    try:
        items_in, is_carousel = _normalize_mint_items(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if not user_id:
        return (
            jsonify(
                {
                    "error": (
                        "Minting requires an authenticated userId. The "
                        "anonymous walletAddress-only mint path has been "
                        "removed."
                    )
                }
            ),
            401,
        )

    uid = verify_firebase_token(request)
    if not uid or uid != user_id:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    try:
        rate_limiting.check_mint_limit(firestore_db, fb_firestore, user_id)
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    try:
        response_data = run_mint_pipeline(
            items_in, user_id, None, is_private, is_carousel
        )
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except MintError as e:
        if e.tx_hash:
            return (
                jsonify(
                    {
                        "error": f"Transaction timeout or error: {e}",
                        "transaction_hash": e.tx_hash,
                        "check_status": f"https://sepolia.etherscan.io/tx/{e.tx_hash}",
                    }
                ),
                500,
            )
        return jsonify({"error": str(e)}), 500

    return jsonify(response_data)


class _GcsNotConfiguredError(Exception):
    """Raised by _resolve_inline_fallback_items when a gcs-sourced item needs
    bucket access that isn't available (503, distinct from a bad upload)."""


def _resolve_inline_fallback_items(items_in, upload_id):
    """The /mint/async inline fallback calls run_mint_pipeline directly (no
    Cloud Tasks worker reads the GCS upload for it). gcs-sourced items arrive
    with image=None, so swap each one for raw_bytes fetched straight from the
    bucket before the pipeline sees it. Inline items pass through unchanged.
    Raises _GcsNotConfiguredError if gcs_bucket is unavailable (can't read
    bytes at all) or ValueError for a missing/oversized blob."""
    resolved = []
    for i, it in enumerate(items_in):
        if it.get("source") != "gcs":
            resolved.append({"image": it["image"], "mediaType": it["mediaType"]})
            continue
        if not gcs_bucket:
            raise _GcsNotConfiguredError("Storage not configured for video")
        blob = gcs_bucket.blob(mint_upload_object_path(upload_id, i))
        if not blob.exists():
            raise ValueError(f"Uploaded video not found for item {i}")
        if (blob.size or 0) > MAX_VIDEO_BYTES:
            raise ValueError(f"Uploaded video too large for item {i}")
        resolved.append({"raw_bytes": blob.download_as_bytes(), "mediaType": it["mediaType"]})
    return resolved


@app.route("/mint/async", methods=["POST"])
def mint_async():
    """
    Async post: the client uploads the image + metadata and gets an instant 202
    so it can lock/close the phone; the slow on-chain mint runs server-side via
    Cloud Tasks (/mint/process). If Cloud Tasks isn't configured, falls back to
    running inline so the app still works before the infra is wired up.
    """
    data = request.get_json()
    if not data or (
        "image" not in data and "media" not in data and data.get("source") != "gcs"
    ):
        return jsonify({"error": "Missing image, media, or source in request body"}), 400

    user_id = data.get("userId")
    is_private = data.get("isPrivate", False)
    caption = (data.get("caption") or "").strip() or None
    circle_slug = data.get("circleSlug") or None
    collect_enabled = bool(data.get("collectEnabled", True))
    collect_price = _normalize_collect_price(data.get("collectPrice", DEFAULT_COLLECT_PRICE))

    try:
        items_in, is_carousel = _normalize_mint_items(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if not user_id:
        return jsonify({"error": "Missing userId"}), 400
    uid = verify_firebase_token(request)
    if not uid or uid != user_id:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    # Idempotency: the client sends a stable uploadId, which IS the mintJobs doc
    # id. Only the first request for an uploadId creates the job — a retry with
    # the same id returns the existing job instead of minting again, so a post
    # can NEVER be created twice (even across app restarts / lost acks).
    upload_id = data.get("uploadId") or uuid.uuid4().hex
    job_ref = firestore_db.collection("mintJobs").document(upload_id)

    def _existing_job_response():
        d = job_ref.get().to_dict() or {}
        out = {"jobId": upload_id, "status": d.get("status", "queued")}
        if d.get("tokenId") is not None:
            out["token_id"] = d["tokenId"]
        return out

    # Idempotent retries must be FREE: short-circuit to the existing job
    # BEFORE the mint counter below, or a client retrying a lost ack (the
    # documented, normal flow) would burn daily/burst quota for a post that
    # already exists and then get 429'd on its next REAL post. The
    # create()/AlreadyExists catches below remain the race-safe backstop for
    # two concurrent first requests (that rare race costs one counter slot,
    # which is acceptable).
    if data.get("uploadId") and job_ref.get().exists:
        return jsonify(_existing_job_response()), 200

    # Combined mint-action counter (shared with /mint, /story-upload,
    # /stitch, /remint-post): checked once here regardless of which branch
    # below actually mints, since BOTH the inline-fallback and queued paths
    # originate from this one client request.
    try:
        rate_limiting.check_mint_limit(firestore_db, fb_firestore, user_id)
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    # Fallback: no queue configured (or no storage) → run inline so posting
    # still works; it just won't survive the app closing mid-mint.
    if not tasks_configured() or not gcs_bucket:
        try:
            job_ref.create(
                {
                    "status": "processing",
                    "userId": user_id,
                    "isPrivate": bool(is_private),
                    "caption": caption,
                    "circleSlug": circle_slug,
                    "collectEnabled": collect_enabled,
                    "collectPrice": collect_price,
                    "createdAt": SERVER_TIMESTAMP,
                }
            )
        except AlreadyExists:
            return jsonify(_existing_job_response()), 200
        try:
            items_in = _resolve_inline_fallback_items(items_in, upload_id)
        except _GcsNotConfiguredError as e:
            job_ref.update({"status": "failed", "error": str(e)})
            _cleanup_mint_upload(upload_id)
            return jsonify({"error": str(e)}), 503
        except ValueError as e:
            job_ref.update({"status": "failed", "error": str(e)})
            _cleanup_mint_upload(upload_id)
            return jsonify({"error": str(e)}), 400
        try:
            response_data = run_mint_pipeline(
                items_in, user_id, None, is_private, is_carousel
            )
        except rate_limiting.CircuitBreakerTripped as e:
            job_ref.update({"status": "failed", "error": str(e)})
            _cleanup_mint_upload(upload_id)
            return _circuit_breaker_response(e)
        except MintError as e:
            job_ref.update({"status": "failed", "error": str(e)})
            _cleanup_mint_upload(upload_id)
            return jsonify({"error": str(e)}), 500
        token_id = response_data["token_id"]
        save_post_server(
            token_id, response_data, user_id, is_private, caption, circle_slug,
            collect_enabled, collect_price
        )
        _credit_post(user_id, response_data)
        job_ref.update(
            {"status": "done", "tokenId": token_id, "finishedAt": SERVER_TIMESTAMP}
        )
        _cleanup_mint_upload(upload_id)
        return (
            jsonify({"jobId": upload_id, "status": "done", "token_id": token_id}),
            200,
        )

    # Async: dedup-create the job, stash the upload, enqueue the worker.
    try:
        job_ref.create(
            {
                "status": "queued",
                "userId": user_id,
                "isPrivate": bool(is_private),
                "caption": caption,
                "circleSlug": circle_slug,
                "collectEnabled": collect_enabled,
                "collectPrice": collect_price,
                "isCarousel": is_carousel,
                "itemCount": len(items_in),
                "itemTypes": [it["mediaType"] for it in items_in],
                "itemSources": [it["source"] for it in items_in],
                "createdAt": SERVER_TIMESTAMP,
            }
        )
    except AlreadyExists:
        return jsonify(_existing_job_response()), 200
    try:
        for i, it in enumerate(items_in):
            if it["source"] == "gcs":
                blob = gcs_bucket.blob(mint_upload_object_path(upload_id, i))
                if not blob.exists():
                    raise ValueError(f"Uploaded video not found for item {i}")
                if (blob.size or 0) > MAX_VIDEO_BYTES:
                    try:
                        blob.delete()
                    except Exception:
                        pass
                    raise ValueError(f"Uploaded video too large for item {i}")
            else:
                _stash_mint_upload(upload_id, i, it["image"])
        enqueue_mint_job(upload_id)
    except ValueError as e:
        try:
            job_ref.delete()
        except Exception:
            pass
        _cleanup_mint_upload(upload_id)
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        print(f"[mint/async] enqueue failed: {e}")
        # Roll back so a retry can cleanly re-create the job.
        try:
            job_ref.delete()
        except Exception:
            pass
        _cleanup_mint_upload(upload_id)
        return jsonify({"error": f"Could not queue upload: {e}"}), 500
    return jsonify({"jobId": upload_id, "status": "queued"}), 202


@app.route("/mint/upload-url", methods=["POST"])
def mint_upload_url():
    from datetime import timedelta
    if not gcs_bucket:
        return jsonify({"error": "Storage not configured"}), 500
    data = request.get_json(silent=True) or {}
    uid = verify_firebase_token(request)
    err, status = validate_upload_url_request(data, uid, MAX_VIDEO_BYTES)
    if err:
        return jsonify({"error": err}), status

    kind = data.get("objectKind")
    try:
        if kind == "mint":
            object_path = mint_upload_object_path(data["uploadId"], int(data.get("index", 0)))
        elif kind == "story":
            object_path = story_object_path(data["userId"], data["storyId"])
        elif kind == "stitch":
            object_path = stitch_object_path(data["stitchId"], int(data.get("index", 0)))
        else:
            return jsonify({"error": "Invalid objectKind"}), 400
    except KeyError as e:
        return jsonify({"error": f"missing {e.args[0]} for objectKind {kind}"}), 400
    except (TypeError, ValueError):
        return jsonify({"error": f"invalid index for objectKind {kind}"}), 400

    required_headers = content_length_range_header(MAX_VIDEO_BYTES)
    blob = gcs_bucket.blob(object_path)
    try:
        upload_url = generate_signed_url(
            blob, method="PUT", expiration=timedelta(minutes=30), headers=required_headers)
    except Exception as e:
        print(f"[mint/upload-url] signing failed: {e}")
        return jsonify({"error": "Could not generate upload URL"}), 500
    return jsonify({
        "uploadUrl": upload_url,
        "objectPath": object_path,
        "requiredHeaders": required_headers,
    }), 200


def build_mint_items(job, download_bytes, read_b64):
    """Build the pipeline's item list from a job doc. gcs items carry raw_bytes;
    inline items carry base64 image. `download_bytes(i)` / `read_b64(i)` fetch
    the payload for item i."""
    count = job.get("itemCount", 1)
    types = job.get("itemTypes", ["photo"])
    sources = job.get("itemSources", ["inline"] * count)
    items = []
    for i in range(count):
        mtype = types[i] if i < len(types) else "photo"
        if (sources[i] if i < len(sources) else "inline") == "gcs":
            items.append({"raw_bytes": download_bytes(i), "mediaType": mtype})
        else:
            items.append({"image": read_b64(i), "mediaType": mtype})
    return items


def sweep_stale_mint_jobs():
    """Fail mint jobs whose worker died without reporting.

    A hard-killed /mint/process (OOM, crash, deploy mid-mint) never runs its
    except block, leaving the job doc in "processing" forever — and the claim
    transaction skips redelivered tasks, so nothing ever rescues it. The client
    shows "Finishing" until the doc reaches a terminal status, so stale jobs
    must be flipped to "failed" for the user to get their repost/discard
    recovery card.

    Transactional per job: a job that turned terminal between the query and
    the flip is left alone, and a slow-but-alive worker that finishes after a
    sweep overwrites "failed" with "done" (correct — the post landed). Never
    re-runs the mint: the dead attempt may have minted on-chain before dying,
    so a re-run could double-mint; recovery is the client's manual repost,
    which uses a fresh uploadId.

    Returns the number of jobs flipped to failed.
    """
    if not firestore_db:
        return 0
    from datetime import timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=STALE_MINT_JOB_MINUTES)
    stuck = (
        firestore_db.collection("mintJobs")
        .where(filter=FieldFilter("status", "in", ["queued", "processing"]))
        .stream()
    )

    flipped = 0
    for snap in stuck:
        d = snap.to_dict() or {}
        # A claimed job ages from when the worker started; a queued one whose
        # task was lost ages from creation.
        last_alive = d.get("startedAt") or d.get("createdAt")
        if last_alive is None or last_alive > cutoff:
            continue
        job_ref = firestore_db.collection("mintJobs").document(snap.id)

        @fb_firestore.transactional
        def _fail_if_still_stuck(txn, ref=job_ref):
            cur = ref.get(transaction=txn).to_dict() or {}
            if cur.get("status") not in ("queued", "processing"):
                return False
            txn.update(
                ref,
                {
                    "status": "failed",
                    "error": "The upload timed out on the server.",
                    "finishedAt": SERVER_TIMESTAMP,
                },
            )
            return True

        try:
            if _fail_if_still_stuck(firestore_db.transaction()):
                flipped += 1
                print(f"[mint/sweep] job {snap.id} stale -> failed")
                _cleanup_mint_upload(snap.id)
        except Exception as e:
            print(f"[mint/sweep] could not fail job {snap.id}: {e}")
    return flipped


@app.route("/mint/sweep", methods=["POST"])
def mint_sweep():
    """Fail stuck mint jobs (see sweep_stale_mint_jobs). Meant to be hit by
    Cloud Scheduler every ~10 minutes; same auth as /mint/process so only the
    scheduler (OIDC) or a caller with the shared secret can trigger it."""
    if not verify_mint_worker(request):
        return jsonify({"error": "Unauthorized"}), 403
    return jsonify({"swept": sweep_stale_mint_jobs()}), 200


def _csam_fetch_ticket_media(ticket_data):
    """Best-effort fetch of the now-published media a pending CSAM ticket
    pointed at, so /csam/sweep can still produce a quarantine copy if the
    ticket later resolves to a match (the content has already been
    published by the time a "pending" ticket exists -- see csam_screening's
    module docstring on the "pending" verdict). Returns (bytes, content_type)
    or None if the media can't be located; a None result still lets the
    incident get recorded (stopping further distribution via the takedown
    matters more than a quarantine copy that can't be produced)."""
    token_id = ticket_data.get("tokenId")
    if token_id and firestore_db and gcs_bucket:
        post_doc = firestore_db.collection("posts").document(str(token_id)).get()
        if post_doc.exists:
            post = post_doc.to_dict() or {}
            media_type = post.get("mediaType", "photo")
            ext, content_type = (
                ("mp4", "video/mp4") if media_type == "video" else ("jpg", "image/jpeg")
            )
            blob = gcs_bucket.blob(f"hq_media/{token_id}.{ext}")
            if blob.exists():
                return blob.download_as_bytes(), content_type

    media_path = ticket_data.get("mediaPath")
    if media_path and gcs_bucket:
        blob = gcs_bucket.blob(media_path.replace("/media/", "", 1))
        if blob.exists():
            content_type = _guess_content_type_from_path(media_path)
            return blob.download_as_bytes(), content_type
    return None


def _guess_content_type_from_path(path: str) -> str:
    """Best-effort content-type guess from a stored mediaPath's extension,
    for quarantine manifests where no media-type field was recorded
    alongside the path (story/avatar/studio tickets)."""
    lower = path.lower()
    if lower.endswith(".mp4"):
        return "video/mp4"
    if lower.endswith(".png"):
        return "image/png"
    return "image/jpeg"


def _csam_takedown_from_ticket(ticket_data):
    """Run the takedown for a CSAM ticket that reconciled to a match.

    Mint-linked tickets (tokenId) reuse the existing /admin/block-post-media
    logic (unpin + blocklist + flag).

    Non-mint sources (story/avatar/studio) have a `mediaPath` instead of a
    tokenId -- these are NOT behind the IPFS blocklist, but they ARE served
    publicly and unauthenticated via GET /media/<path> (see serve_media), so
    deleting the GCS object at mediaPath IS the correct and sufficient
    takedown for them.
    """
    token_id = ticket_data.get("tokenId")
    if token_id:
        _block_post_media_internal(
            str(token_id), [], "csam_match", "system:csam-sweep"
        )
        return

    media_path = ticket_data.get("mediaPath")
    if media_path and gcs_bucket:
        try:
            blob = gcs_bucket.blob(media_path.replace("/media/", "", 1))
            if blob.exists():
                blob.delete()
                print(f"[csam/sweep] deleted {media_path} (source={ticket_data.get('source')})")
        except Exception as e:
            print(f"[csam/sweep] failed to delete {media_path}: {e}")
        # NOTE (avatar specifically): the user's profile avatarUrl field is
        # owned and written by the mobile client directly in Firestore, not
        # by this server (/avatar-upload only returns the mediaPath; it
        # never writes users/{uid} itself) -- there is no authoritative
        # server-side field name/path to clear here without risking writing
        # to the wrong place. The GCS object is gone either way (so the URL
        # 404s), but clearing the stale Firestore reference is a Phase 2 item
        # (either give /avatar-upload ownership of that write, or have the
        # sweep look up a known schema once legal/product confirm one).
        return

    print(
        f"[csam/sweep] no tokenId/mediaPath linkage on ticket (source="
        f"{ticket_data.get('source')}); skipping takedown"
    )


@app.route("/csam/sweep", methods=["POST"])
def csam_sweep():
    """Reconcile pending CSAM screening tickets (a WebPurify imgstatus check
    may have resolved to flagged/approved/declined since submission) and
    purge quarantined evidence past its retention window. Same auth as
    /mint/sweep -- meant to be hit by Cloud Scheduler.

    A ticket that reconciles to a match gets quarantine+incident FIRST (via
    csam_screening.handle_match), THEN the public takedown -- never
    delete-first (spec Sec 6)."""
    if not verify_mint_worker(request):
        return jsonify({"error": "Unauthorized"}), 403
    reconcile_result = csam_screening.sweep_reconcile_pending_tickets(
        firestore_db, gcs_client,
        fetch_media_fn=_csam_fetch_ticket_media,
        block_fn=_csam_takedown_from_ticket,
        send_admin_alert_fn=_csam_notify_admins,
    )
    purged = csam_screening.sweep_purge_expired_incidents(firestore_db, gcs_client)
    return jsonify({**reconcile_result, "purged": purged}), 200


@app.route("/mint/process", methods=["POST"])
def mint_process():
    """
    Cloud Tasks worker: runs the slow mint for a queued job, then creates the
    post + credits points server-side. Only Cloud Tasks (OIDC) or a caller with
    the shared secret may invoke it. Never retried (returns 200 even on failure)
    so a re-delivered task can't double-mint.
    """
    if not verify_mint_worker(request):
        return jsonify({"error": "Unauthorized"}), 403
    if not firestore_db or not gcs_bucket:
        return jsonify({"error": "Server not configured"}), 500

    # Opportunistic rescue: each worker run also sweeps jobs an earlier,
    # hard-killed worker left behind, so stuck jobs clear on the next post
    # even if the Cloud Scheduler sweep isn't configured.
    try:
        sweep_stale_mint_jobs()
    except Exception as e:
        print(f"[mint/process] opportunistic sweep failed (non-blocking): {e}")

    data = request.get_json(silent=True) or {}
    job_id = data.get("jobId")
    if not job_id:
        return jsonify({"error": "Missing jobId"}), 400

    job_ref = firestore_db.collection("mintJobs").document(job_id)

    # Claim the job transactionally so a re-delivered task can't double-mint.
    @fb_firestore.transactional
    def _claim(txn):
        snap = job_ref.get(transaction=txn)
        if not snap.exists:
            return None
        d = snap.to_dict()
        if d.get("status") != "queued":
            return False
        txn.update(job_ref, {"status": "processing", "startedAt": SERVER_TIMESTAMP})
        return d

    job = _claim(firestore_db.transaction())
    if job is None:
        return jsonify({"error": "Job not found"}), 404
    if job is False:
        return jsonify({"status": "skipped"}), 200

    user_id = job["userId"]
    is_private = job.get("isPrivate", False)
    caption = job.get("caption")
    circle_slug = job.get("circleSlug")
    collect_enabled = job.get("collectEnabled", True)
    collect_price = job.get("collectPrice", DEFAULT_COLLECT_PRICE)
    is_carousel = job.get("isCarousel", False)

    try:
        items_in = build_mint_items(
            job,
            download_bytes=lambda i: gcs_bucket.blob(
                mint_upload_object_path(job_id, i)).download_as_bytes(),
            read_b64=lambda i: _read_mint_upload(job_id, i),
        )
        response_data = run_mint_pipeline(
            items_in, user_id, None, is_private, is_carousel
        )
        token_id = response_data["token_id"]
        save_post_server(
            token_id, response_data, user_id, is_private, caption, circle_slug,
            collect_enabled, collect_price
        )
        _credit_post(user_id, response_data)
        job_ref.update(
            {"status": "done", "tokenId": token_id, "finishedAt": SERVER_TIMESTAMP}
        )
    except Exception as e:
        print(f"[mint/process] job {job_id} failed: {e}")
        job_ref.update(
            {"status": "failed", "error": str(e), "finishedAt": SERVER_TIMESTAMP}
        )
        _cleanup_mint_upload(job_id)
        return jsonify({"status": "failed", "error": str(e)}), 200

    _cleanup_mint_upload(job_id)
    return jsonify({"status": "done", "tokenId": token_id}), 200


def generate_signed_url(blob, method, expiration, headers=None):
    """v4 signed URL. On Cloud Run (no key file) self-impersonate via IAM
    signBlob; locally with a key file sign directly. `headers` are headers the
    caller MUST send with the request (e.g. content-length-range for uploads)."""
    import google.auth  # noqa: F401
    from google.auth import impersonated_credentials as imp_creds

    credentials = gcs_client._credentials
    scope = "https://www.googleapis.com/auth/devstorage.read_write"
    if not hasattr(credentials, "sign_bytes"):
        target_principal = getattr(credentials, "service_account_email", None)
        if target_principal == "default":
            # Compute credentials report the literal placeholder "default"
            # until their first token refresh resolves the real SA email from
            # the metadata server. On a cold instance whose first GCS use is a
            # signing call (e.g. /mint/upload-url — unlike /media, it does no
            # blob.exists() read first), impersonating "default" fails and
            # every signed-URL request 500s until some other GCS call warms
            # the credentials. Refresh explicitly so the real email is used.
            from google.auth.transport import requests as google_auth_requests

            credentials.refresh(google_auth_requests.Request())
            target_principal = getattr(credentials, "service_account_email", None)
        if not target_principal or target_principal == "default":
            raise RuntimeError("Current GCS credentials cannot sign URLs")
        signing_credentials = imp_creds.Credentials(
            source_credentials=credentials,
            target_principal=target_principal,
            target_scopes=[scope],
        )
        return blob.generate_signed_url(
            version="v4", expiration=expiration, method=method,
            headers=headers or None, credentials=signing_credentials)
    return blob.generate_signed_url(
        version="v4", expiration=expiration, method=method, headers=headers or None)


def _csam_sign_url(blob, method, expiration):
    """Adapter passed to csam_screening as `sign_url_fn`: reuses the same
    self-impersonating v4 signing path as every other signed URL in this
    file (see generate_signed_url) rather than reinventing GCS signing."""
    return generate_signed_url(blob, method=method, expiration=expiration)


def _send_push_to_uid(uid, title, body, data):
    """Minimal FCM send to one user's own registered devices: no
    per-notification-type preference gate (used for system/admin alerts, not
    social notifications) and no badge management. Shares the token-fetch +
    messaging.send_each + prune-on-failure shape already established by
    /push/notify, kept as its own small function (rather than refactoring
    that route, which has no direct test coverage of its own) specifically
    so the CSAM admin alert below has exactly one place that talks FCM."""
    if not firestore_db:
        return 0
    token_docs = list(
        firestore_db.collection("users").document(uid).collection("pushTokens").stream()
    )
    if not token_docs:
        return 0
    messages = [
        messaging.Message(
            token=d.id,
            notification=messaging.Notification(title=title, body=body),
            data={k: str(v) for k, v in (data or {}).items() if v is not None},
        )
        for d in token_docs
    ]
    resp = messaging.send_each(messages)
    for i, r in enumerate(resp.responses):
        if not r.success:
            exc = r.exception
            if isinstance(exc, (messaging.UnregisteredError, ValueError)) or "not a valid FCM" in str(exc):
                token_docs[i].reference.delete()
    return resp.success_count


def _csam_notify_admins(incident_id, uid, source, screen_result):
    """Best-effort push alert to every MODERATION_ADMIN_EMAILS admin that a
    CSAM incident was just recorded. Passed into csam_screening.handle_match
    as `send_admin_alert_fn` -- lives here (not in csam_screening.py) because
    it needs firebase_auth + the push stack, both of which already live in
    this file. Never raises: handle_match already wraps this call, but it
    guards its own steps too so one admin's lookup failing doesn't skip the
    rest."""
    print(
        f"[csam][CRITICAL] incident={incident_id} uid={uid} source={source} "
        f"provider={screen_result.provider} verdict={screen_result.verdict}"
    )
    if not firestore_db:
        return
    for email in _get_admin_emails():
        try:
            admin_user = firebase_auth.get_user_by_email(email)
        except Exception as e:
            print(f"[csam] admin lookup failed for {email}: {e}")
            continue
        try:
            _send_push_to_uid(
                admin_user.uid,
                "CSAM incident detected",
                f"Incident {incident_id} needs review.",
                {"type": "csam_incident", "incidentId": incident_id},
            )
        except Exception as e:
            print(f"[csam] admin push failed for {email}: {e}")


@app.route("/media/<path:blob_path>", methods=["GET", "HEAD"])
def serve_media(blob_path):
    """
    Serves media from GCS. Tries signed URL redirect first (Cloud Run),
    falls back to proxying bytes (local dev where signing isn't available).
    """
    from flask import Response, redirect
    from datetime import timedelta

    if not gcs_bucket:
        return jsonify({"error": "Storage not configured"}), 500

    blob = gcs_bucket.blob(blob_path)

    if not blob.exists():
        return jsonify({"error": "File not found"}), 404

    # Generate a signed URL and redirect.
    # On Cloud Run (no key file), the SA impersonates itself to access
    # the IAM signBlob API. Locally with a key file, signs directly.
    # Ref: https://bluerider.software/presigning-gcs-urls-for-cloud-run-app-with-an-attached-service-account/
    try:
        signed_url = generate_signed_url(blob, method="GET", expiration=timedelta(hours=1))
        return redirect(signed_url)
    except Exception as e:
        print(f"Signed URL failed, falling back to proxy: {e}")

    # Fallback: proxy the bytes (local dev with user credentials)
    blob.reload()
    file_size = blob.size
    content_type = blob.content_type or "application/octet-stream"
    range_header = request.headers.get("Range")

    if request.method == "HEAD":
        return Response(
            b"",
            status=200,
            content_type=content_type,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(file_size),
            },
        )

    if range_header:
        range_match = range_header.replace("bytes=", "").split("-", 1)
        start = int(range_match[0] or 0)
        end = int(range_match[1]) if len(range_match) > 1 and range_match[1] else file_size - 1
        end = min(end, file_size - 1)
        if start > end or start >= file_size:
            return Response(
                b"",
                status=416,
                headers={
                    "Content-Range": f"bytes */{file_size}",
                    "Accept-Ranges": "bytes",
                },
            )
        length = end - start + 1

        content = blob.download_as_bytes(start=start, end=end)

        return Response(
            content,
            status=206,
            content_type=content_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(length),
                "Cache-Control": "public, max-age=86400",
            },
        )
    else:
        content = blob.download_as_bytes()
        return Response(
            content,
            content_type=content_type,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(file_size),
                "Cache-Control": "public, max-age=86400",
            },
        )


@app.route("/unlock-post", methods=["POST"])
def unlock_post():
    """
    POST endpoint to decrypt private post URLs for authorized viewers.
    Body: { tokenId, viewerId }
    Returns decrypted ipfsUrl and hqMediaUrl if viewer is the owner or a follower.
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json()
    if not data or "tokenId" not in data:
        return jsonify({"error": "Missing tokenId"}), 400

    token_id = str(data["tokenId"])
    # Derive the viewer from the verified token — never trust a body viewerId
    # (a caller could pass the owner's id and decrypt any private post). The
    # owner/follower check below runs against this uid. Clients may still send
    # viewerId in the body; it is ignored.
    viewer_id = verify_firebase_token(request)
    if not viewer_id:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    try:
        # Read the post from Firestore
        post_ref = firestore_db.collection("posts").document(token_id)
        post_doc = post_ref.get()

        if not post_doc.exists:
            return jsonify({"error": "Post not found"}), 404

        post_data = post_doc.to_dict()
        owner_id = post_data.get("userId")
        is_private = post_data.get("isPrivate", False)

        if not is_private:
            # Not private, return URLs as-is (they're not encrypted)
            response = {
                "ipfsUrl": post_data.get("ipfsUrl", ""),
                "hqMediaUrl": post_data.get("hqMediaUrl", ""),
            }
            if post_data.get("media"):
                response["media"] = post_data["media"]
            return jsonify(response)

        # Check authorization: owner or follower
        is_owner = viewer_id == owner_id
        is_follower = False

        if not is_owner:
            follower_ref = (
                firestore_db.collection("users")
                .document(owner_id)
                .collection("followers")
                .document(viewer_id)
            )
            follower_doc = follower_ref.get()
            is_follower = follower_doc.exists

        if not is_owner and not is_follower:
            return jsonify({"error": "Not authorized to view this private post"}), 403

        # Decrypt URLs
        encrypted_ipfs = post_data.get("ipfsUrl", "")
        encrypted_hq = post_data.get("hqMediaUrl", "")

        decrypted_ipfs = ""
        decrypted_hq = ""

        try:
            if encrypted_ipfs:
                decrypted_ipfs = decrypt_url(encrypted_ipfs)
        except Exception:
            decrypted_ipfs = encrypted_ipfs  # Might be an old unencrypted URL

        try:
            if encrypted_hq:
                decrypted_hq = decrypt_url(encrypted_hq)
        except Exception:
            decrypted_hq = encrypted_hq

        # Carousel posts: decrypt every item in the media array too
        unlocked_media = []
        for item in post_data.get("media") or []:
            entry = dict(item)
            for key in ("ipfsUrl", "hqMediaUrl"):
                value = entry.get(key)
                if value:
                    try:
                        entry[key] = decrypt_url(value)
                    except Exception:
                        pass  # old/unencrypted value — return as stored
            unlocked_media.append(entry)

        response = {
            "ipfsUrl": decrypted_ipfs,
            "hqMediaUrl": decrypted_hq,
        }
        if unlocked_media:
            response["media"] = unlocked_media
        return jsonify(response)

    except Exception as e:
        print(f"Unlock post error: {e}")
        return jsonify({"error": f"Error unlocking post: {e}"}), 500


def _get_admin_emails():
    """Comma-separated allow-list of moderator emails from MODERATION_ADMIN_EMAILS."""
    raw = os.getenv("MODERATION_ADMIN_EMAILS", "")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


@app.route("/admin/stats", methods=["GET"])
def admin_stats():
    """
    Aggregate platform stats for the admin dashboard. Admin-only (same
    MODERATION_ADMIN_EMAILS gate as /admin/unlock-post). Returns totals for
    posts, users, and engagement, plus a combined interactions total.
    Uses Firestore count() aggregations (O(1), not full reads).
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    # Verify the caller is an authenticated admin.
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Missing bearer token"}), 401
    try:
        decoded = firebase_auth.verify_id_token(auth_header.split("Bearer ")[1])
    except Exception:
        return jsonify({"error": "Invalid or expired token"}), 401
    admin_emails = _get_admin_emails()
    caller_email = (decoded.get("email") or "").lower()
    if not admin_emails:
        return jsonify({"error": "Server has no MODERATION_ADMIN_EMAILS configured"}), 500
    if caller_email not in admin_emails:
        return jsonify({"error": "Not authorized"}), 403

    def _count(query):
        try:
            return query.count().get()[0][0].value
        except Exception as e:
            print(f"[admin/stats] count failed: {e}")
            return None

    posts = _count(firestore_db.collection("posts"))
    users = _count(firestore_db.collection("users"))
    # collection_group("likes") counts post likes AND comment likes (both are
    # subcollections named "likes") — acceptable as "all engagement" for now.
    likes = _count(firestore_db.collection_group("likes"))
    comments = _count(firestore_db.collection_group("comments"))
    reactions = _count(firestore_db.collection_group("reactions"))
    collects = _count(firestore_db.collection("collections"))
    follows = _count(firestore_db.collection_group("following"))
    stories = _count(firestore_db.collection("stories"))
    story_views = _count(firestore_db.collection_group("views"))
    dm_threads = _count(firestore_db.collection("dmThreads"))
    messages = _count(firestore_db.collection_group("messages"))

    total_interactions = sum(
        v for v in (likes, comments, reactions, collects, follows) if isinstance(v, int)
    )

    # Daily active (proxy): distinct users who created a post or story in the
    # last 24h. There is no per-user lastActive field yet, so this counts
    # content creators only, not viewers/likers. Upgrade to true DAU by adding
    # a lastActive timestamp on users/{uid} and counting it here.
    daily_active = None
    try:
        from datetime import timedelta
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        active_ids = set()
        for coll in ("posts", "stories"):
            for d in firestore_db.collection(coll).where("createdAt", ">=", cutoff).stream():
                uid_v = d.to_dict().get("userId")
                if uid_v:
                    active_ids.add(uid_v)
        daily_active = len(active_ids)
    except Exception as e:
        print(f"[admin/stats] dailyActive failed: {e}")

    return jsonify({
        "posts": posts,
        "users": users,
        "interactions": total_interactions,
        "dailyActive": daily_active,
        "stories": stories,
        "storyViews": story_views,
        "dmThreads": dm_threads,
        "messages": messages,
        "breakdown": {
            "likes": likes,
            "comments": comments,
            "reactions": reactions,
            "collects": collects,
            "follows": follows,
        },
    })


@app.route("/admin/top-performers", methods=["GET"])
def admin_top_performers():
    """
    All-time top performers, ranked by interactions received. Admin-only.
    - topPosts: posts ranked by (likes + comments + reactions + collects).
    - topProfiles: users ranked by the sum of interactions across their posts.
    Scans the full posts collection (using the denormalized counter fields),
    so it's heavier than /admin/stats — call it on demand, not on a poll.
    ?limit=N (default 10).
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Missing bearer token"}), 401
    try:
        decoded = firebase_auth.verify_id_token(auth_header.split("Bearer ")[1])
    except Exception:
        return jsonify({"error": "Invalid or expired token"}), 401
    admin_emails = _get_admin_emails()
    caller_email = (decoded.get("email") or "").lower()
    if not admin_emails:
        return jsonify({"error": "Server has no MODERATION_ADMIN_EMAILS configured"}), 500
    if caller_email not in admin_emails:
        return jsonify({"error": "Not authorized"}), 403

    limit = request.args.get("limit", default=10, type=int)

    def _post_interactions(data):
        likes = data.get("likesCount", 0) or 0
        comments = data.get("commentsCount", 0) or 0
        collects = data.get("collectsCount", 0) or 0
        rc = data.get("reactionCounts")
        reactions = (
            sum(v for v in rc.values() if isinstance(v, (int, float)))
            if isinstance(rc, dict) else 0
        )
        return int(likes + comments + collects + reactions)

    top_posts = []
    profile_totals = {}  # userId -> {"interactions": n, "posts": n}
    try:
        for d in firestore_db.collection("posts").stream():
            data = d.to_dict()
            score = _post_interactions(data)
            uid_v = data.get("userId")
            top_posts.append({
                "tokenId": data.get("tokenId"),
                "userId": uid_v,
                "userEmail": data.get("userEmail", ""),
                "interactions": score,
                "likes": data.get("likesCount", 0) or 0,
                "comments": data.get("commentsCount", 0) or 0,
            })
            if uid_v:
                t = profile_totals.setdefault(uid_v, {"interactions": 0, "posts": 0})
                t["interactions"] += score
                t["posts"] += 1
    except Exception as e:
        return jsonify({"error": f"Failed to scan posts: {e}"}), 500

    top_posts.sort(key=lambda p: p["interactions"], reverse=True)
    top_posts = top_posts[:limit]

    top_profiles = [{"userId": uid_v, **vals} for uid_v, vals in profile_totals.items()]
    top_profiles.sort(key=lambda p: p["interactions"], reverse=True)
    top_profiles = top_profiles[:limit]

    # Resolve display names for the top results only (<= limit lookups each).
    name_cache = {}

    def _username(uid_v):
        if not uid_v:
            return None
        if uid_v in name_cache:
            return name_cache[uid_v]
        name = uid_v
        try:
            snap = firestore_db.collection("users").document(uid_v).get()
            if snap.exists:
                dd = snap.to_dict()
                name = dd.get("username") or dd.get("email") or uid_v
        except Exception:
            pass
        name_cache[uid_v] = name
        return name

    for p in top_posts:
        p["username"] = _username(p.get("userId"))
    for p in top_profiles:
        p["username"] = _username(p.get("userId"))

    # Top referral codes: rank referrers by how many users signed up via their
    # code. On a user doc, `referredBy` stores the REFERRER's uid; the user's
    # own code is `referralCode`. One pass over users groups + counts them.
    referred_count = {}       # referrer_uid -> number of users they referred
    referrer_info = {}        # uid -> {"username", "referralCode"}
    try:
        for d in firestore_db.collection("users").stream():
            data = d.to_dict()
            # referralCode / referredBy now live on the private rewards subdoc.
            rewards = _get_rewards(d.id)
            referrer_info[d.id] = {
                "username": data.get("username") or data.get("email"),
                "referralCode": rewards.get("referralCode"),
            }
            rb = rewards.get("referredBy")
            if rb:
                referred_count[rb] = referred_count.get(rb, 0) + 1
    except Exception as e:
        print(f"[admin/top-performers] referral scan failed: {e}")

    top_referrers = [
        {
            "userId": ref_uid,
            "username": referrer_info.get(ref_uid, {}).get("username") or ref_uid,
            "referralCode": referrer_info.get(ref_uid, {}).get("referralCode"),
            "referredUsers": count,
        }
        for ref_uid, count in referred_count.items()
    ]
    top_referrers.sort(key=lambda r: r["referredUsers"], reverse=True)
    top_referrers = top_referrers[:limit]

    return jsonify({
        "topPosts": top_posts,
        "topProfiles": top_profiles,
        "topReferrers": top_referrers,
    })


@app.route("/admin/unlock-post", methods=["POST"])
def admin_unlock_post():
    """
    POST endpoint for the moderation client to decrypt private post URLs.
    Auth: Firebase ID token (Authorization: Bearer <token>) whose email is in
    the MODERATION_ADMIN_EMAILS allow-list. Unlike /unlock-post this does not
    require ownership/following -- it is for moderators reviewing any post.
    Body: { tokenId }
    Returns decrypted ipfsUrl, hqMediaUrl, thumbnailUrl, mediaType (+ media[]).
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    # Verify the caller is an authenticated admin.
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Missing bearer token"}), 401
    try:
        decoded = firebase_auth.verify_id_token(auth_header.split("Bearer ")[1])
    except Exception:
        return jsonify({"error": "Invalid or expired token"}), 401

    admin_emails = _get_admin_emails()
    caller_email = (decoded.get("email") or "").lower()
    if not admin_emails:
        return jsonify({"error": "Server has no MODERATION_ADMIN_EMAILS configured"}), 500
    if caller_email not in admin_emails:
        return jsonify({"error": "Not authorized"}), 403

    data = request.get_json()
    if not data or "tokenId" not in data:
        return jsonify({"error": "Missing tokenId"}), 400
    token_id = str(data["tokenId"])

    def _maybe_decrypt(value):
        if not value:
            return ""
        try:
            return decrypt_url(value)
        except Exception:
            return value  # old/unencrypted value -- return as stored

    try:
        post_doc = firestore_db.collection("posts").document(token_id).get()
        if not post_doc.exists:
            return jsonify({"error": "Post not found"}), 404
        post_data = post_doc.to_dict()

        response = {
            "ipfsUrl": _maybe_decrypt(post_data.get("ipfsUrl", "")),
            "hqMediaUrl": _maybe_decrypt(post_data.get("hqMediaUrl", "")),
            "thumbnailUrl": _maybe_decrypt(post_data.get("thumbnailUrl", "")),
            "mediaType": post_data.get("mediaType", "photo"),
        }
        unlocked_media = []
        for item in post_data.get("media") or []:
            entry = dict(item)
            for key in ("ipfsUrl", "hqMediaUrl", "thumbnailUrl"):
                if entry.get(key):
                    entry[key] = _maybe_decrypt(entry[key])
            unlocked_media.append(entry)
        if unlocked_media:
            response["media"] = unlocked_media
        return jsonify(response)
    except Exception as e:
        print(f"Admin unlock post error: {e}")
        return jsonify({"error": f"Error unlocking post: {e}"}), 500


@app.route("/ipfs/<cid>", methods=["GET"])
@app.route("/ipfs/<cid>/<path:subpath>", methods=["GET"])
def serve_ipfs(cid, subpath=None):
    """
    Public redirect to the configured IPFS gateway, EXCEPT for CIDs on the
    blockedCids blocklist (see _is_cid_blocked). This is the one place every
    client (mobile app, moderation client, any future one) resolves ipfs://
    media to an https URL, so a takedown here is enforced everywhere, even
    against third parties that re-pinned the same CID elsewhere -- unlike
    unpinning our own copy, which only removes OUR copy.

    - 400 if `cid` doesn't look like a CID (defense against path traversal /
      garbage input reaching Firestore or the upstream gateway).
    - 451 ("Unavailable For Legal Reasons") if the CID is blocked. 451 is the
      status code that exists specifically for content withheld in response
      to a legal/policy demand -- 403/404 would misleadingly suggest a
      permissions or not-found problem instead of a deliberate takedown.
      Cache-Control: no-store so a stale "still available" response is never
      served from an intermediate cache after a block.
    - 302 redirect to IPFS_REDIRECT_GATEWAY otherwise, with a short
      Cache-Control so a later block propagates to caches/clients within
      about 5 minutes instead of being cached indefinitely.
    """
    if not CID_PATTERN.match(cid):
        return jsonify({"error": "Invalid CID"}), 400

    if _is_cid_blocked(cid):
        response = jsonify({"error": "This content has been removed"})
        response.status_code = 451
        response.headers["Cache-Control"] = "no-store"
        return response

    target = IPFS_REDIRECT_GATEWAY + cid
    if subpath:
        target = f"{target}/{subpath}"
    redirect_response = redirect(target, code=302)
    redirect_response.headers["Cache-Control"] = "public, max-age=300"
    return redirect_response


@app.route("/admin/block-post-media", methods=["POST"])
def admin_block_post_media():
    """
    Admin takedown: best-effort unpins a post's media and permanently adds
    every CID it can find for that post (or any explicitly supplied CIDs) to
    the blockedCids blocklist, so GET /ipfs/<cid> starts returning 451 for
    them immediately. This is the REAL "reject" action -- today the
    moderation client's reject only flags the Firestore post doc and leaves
    the content pinned/servable, so this route also applies that same
    flagged/moderationStatus write for parity with the existing flow (not
    duplicated moderation logic, just the same two fields).

    Auth: same Firebase-ID-token + MODERATION_ADMIN_EMAILS allow-list as
    /admin/unlock-post.
    Body: { tokenId?: str, cids?: list[str], reason?: str } -- at least one of
    tokenId/cids is required.
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    # Verify the caller is an authenticated admin.
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Missing bearer token"}), 401
    try:
        decoded = firebase_auth.verify_id_token(auth_header.split("Bearer ")[1])
    except Exception:
        return jsonify({"error": "Invalid or expired token"}), 401

    admin_emails = _get_admin_emails()
    caller_email = (decoded.get("email") or "").lower()
    if not admin_emails:
        return jsonify({"error": "Server has no MODERATION_ADMIN_EMAILS configured"}), 500
    if caller_email not in admin_emails:
        return jsonify({"error": "Not authorized"}), 403

    data = request.get_json() or {}
    # Presence check, not truthiness: tokenId 0 is a valid token (same pattern
    # as /admin/unlock-post, which uses `"tokenId" not in data`).
    raw_token_id = data.get("tokenId")
    token_id = str(raw_token_id) if raw_token_id is not None and raw_token_id != "" else None
    explicit_cids = data.get("cids") or []
    reason = data.get("reason") or "moderation"
    if not token_id and not explicit_cids:
        return jsonify({"error": "Provide tokenId and/or cids"}), 400

    if not isinstance(explicit_cids, list):
        return jsonify({"error": "cids must be a list of CID strings"}), 400
    for c in explicit_cids:
        # isinstance guard: a non-string element would TypeError inside
        # re.match and turn a bad request into a 500.
        if not isinstance(c, str) or not CID_PATTERN.match(c):
            return jsonify({"error": f"Invalid cid: {c}"}), 400

    result = _block_post_media_internal(token_id, explicit_cids, reason, caller_email)
    if result is None:
        return jsonify({"error": "Post not found"}), 404
    return jsonify(result)


def _block_post_media_internal(token_id, explicit_cids, reason, caller_email):
    """Core of /admin/block-post-media, split out so the CSAM sweep's
    reconcile-then-takedown path (see /csam/sweep and the design spec Sec 6 --
    quarantine+incident must run BEFORE this, never after) can invoke the
    exact same unpin + blocklist + flag logic instead of duplicating it.
    Auth and request validation stay in the route; this assumes both already
    passed.

    Returns None if `token_id` was given but no such post exists (and there
    are no explicit_cids to fall back on) -- the route maps that to 404.
    Otherwise returns {"success", "blockedCids", "unpinned"}.
    """
    def _maybe_decrypt(value):
        if not value:
            return ""
        try:
            return decrypt_url(value)
        except Exception:
            return value  # old/unencrypted value -- return as stored

    post_ref = None
    post_data = None
    if token_id:
        post_ref = firestore_db.collection("posts").document(token_id)
        post_doc = post_ref.get()
        if post_doc.exists:
            post_data = post_doc.to_dict()
        elif not explicit_cids:
            return None

    collected_cids = set(explicit_cids)

    def _collect_cid(cid):
        # Derived CIDs (post doc / on-chain tokenURI) get the same format
        # check as explicit ones: blockedCids doc IDs must stay well-formed.
        if not cid:
            return
        if CID_PATTERN.match(cid):
            collected_cids.add(cid)
        else:
            print(f"[admin/block-post-media] skipping malformed cid {cid!r}")

    if post_data is not None:
        _collect_cid(_extract_cid(_maybe_decrypt(post_data.get("ipfsUrl", ""))))
        for item in post_data.get("media") or []:
            _collect_cid(_extract_cid(_maybe_decrypt(item.get("ipfsUrl", ""))))
        # The minted ERC-721 metadata CID (the tokenURI) isn't persisted on the
        # post doc -- it exists only on-chain -- so fetch it there, best-effort.
        try:
            token_uri = contract.functions.tokenURI(int(token_id)).call()
            _collect_cid(_extract_cid(token_uri))
        except Exception as e:
            print(
                f"[admin/block-post-media] tokenURI lookup failed for "
                f"{token_id} (non-fatal): {e}"
            )

    unpinned = post_data is not None
    if post_data is not None:
        try:
            unpin_post_media(post_data)
        except Exception as e:
            print(f"[admin/block-post-media] unpin failed (non-fatal): {e}")

    for cid in collected_cids:
        firestore_db.collection("blockedCids").document(cid).set({
            "reason": reason,
            "tokenId": token_id,
            "blockedBy": caller_email,
            "blockedAt": SERVER_TIMESTAMP,
        })

    if post_ref is not None and post_data is not None:
        post_ref.set({"flagged": True, "moderationStatus": "rejected"}, merge=True)

    _invalidate_blocked_cids_cache()

    return {
        "success": True,
        "blockedCids": sorted(collected_cids),
        "unpinned": unpinned,
    }


@app.route("/admin/unblock-cid", methods=["POST"])
def admin_unblock_cid():
    """
    Reverses /admin/block-post-media for a single CID: deletes it from the
    blockedCids blocklist so GET /ipfs/<cid> resumes redirecting to the
    gateway for it. Does not re-pin content or touch a post's
    flagged/moderationStatus fields -- those are separate, deliberate
    moderation-client actions.

    Auth: same Firebase-ID-token + MODERATION_ADMIN_EMAILS allow-list as
    /admin/unlock-post.
    Body: { cid }
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Missing bearer token"}), 401
    try:
        decoded = firebase_auth.verify_id_token(auth_header.split("Bearer ")[1])
    except Exception:
        return jsonify({"error": "Invalid or expired token"}), 401

    admin_emails = _get_admin_emails()
    caller_email = (decoded.get("email") or "").lower()
    if not admin_emails:
        return jsonify({"error": "Server has no MODERATION_ADMIN_EMAILS configured"}), 500
    if caller_email not in admin_emails:
        return jsonify({"error": "Not authorized"}), 403

    data = request.get_json()
    if not data or "cid" not in data:
        return jsonify({"error": "Missing cid"}), 400
    cid = data["cid"]
    # Validate before using as a Firestore document ID, matching the block path.
    # A malformed value can never be a real blockedCids entry (those IDs are all
    # CID_PATTERN-checked at write time), so rejecting it here is safe and keeps
    # a slash-containing value from being interpreted as a nested Firestore path.
    if not isinstance(cid, str) or not CID_PATTERN.match(cid):
        return jsonify({"error": "Invalid cid"}), 400

    firestore_db.collection("blockedCids").document(cid).delete()
    _invalidate_blocked_cids_cache()
    return jsonify({"success": True})


VALID_REPORT_REASONS = {"spam", "nudity", "violence", "harassment", "other"}


@app.route("/report-post", methods=["POST"])
def report_post():
    """
    POST endpoint for a mobile-app user to report a post.
    Auth: Firebase ID token (Authorization: Bearer <token>).
    Body: { tokenId, reason }, reason one of VALID_REPORT_REASONS.
    Records the reporter's report in /posts/{tokenId}/reports/{uid} (one doc
    per uid so a reporter can't inflate the count), recounts authoritatively
    from the subcollection, and applies autoflag_should_flag. Only the server
    ever writes `flagged`.
    """
    # --- auth: Bearer Firebase ID token ---
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "missing bearer token"}), 401
    id_token = auth_header.split(" ", 1)[1]
    try:
        decoded = firebase_auth.verify_id_token(id_token)
    except Exception:
        return jsonify({"error": "invalid token"}), 401
    uid = decoded["uid"]
    email = decoded.get("email", "")

    # --- validate body ---
    data = request.get_json(silent=True) or {}
    token_id = data.get("tokenId")
    reason = data.get("reason")
    if token_id is None or reason not in VALID_REPORT_REASONS:
        return jsonify({"error": "invalid tokenId or reason"}), 400
    token_id = str(token_id)

    post_ref = firestore_db.collection("posts").document(token_id)
    snap = post_ref.get()
    if not snap.exists:
        return jsonify({"error": "post not found"}), 404
    post = snap.to_dict() or {}

    # --- record this reporter's report (one doc per uid) ---
    post_ref.collection("reports").document(uid).set({
        "reporterId": uid,
        "reporterEmail": email,
        "reason": reason,
        "createdAt": SERVER_TIMESTAMP,
    })

    # --- authoritative recount from the subcollection ---
    reason_counts = {}
    total = 0
    for rdoc in post_ref.collection("reports").stream():
        r = rdoc.to_dict() or {}
        rk = r.get("reason", "other")
        reason_counts[rk] = reason_counts.get(rk, 0) + 1
        total += 1

    likes_count = post.get("likesCount", 0) or 0
    moderation_status = post.get("moderationStatus")

    update = {"reportsCount": total, "reportReasonCounts": reason_counts}
    flagged = bool(post.get("flagged"))
    if not flagged and autoflag_should_flag(total, likes_count, moderation_status):
        flagged = True
        update.update({
            "flagged": True,
            "flagSource": "user_report",
            "moderationStatus": "pending",
            "flaggedAt": SERVER_TIMESTAMP,
            "flagReason": f"Auto-flagged: {total} user reports",
        })

    post_ref.set(update, merge=True)
    return jsonify({"reportsCount": total, "flagged": flagged}), 200


def mint_story_nft_background(story_id, user_id, media_b64, media_type):
    """
    Daemon-thread mint of a story NFT, run after /story-upload has responded.
    Accepted failure mode: the story still works as an ephemeral story --
    log and drop, no retry queue. The NFT (and its IPFS pin) intentionally
    outlives the 24h story expiry; the cleanup sweep only removes GCS +
    Firestore, and the token keeps showing in /tokens/virtual/<uid>.
    """
    try:
        if not firestore_db:
            print(f"Story mint {story_id}: Firestore not configured, skipping")
            return

        # 1. Account privacy flag (default False). The flag itself is owned by
        #    the settings/account-privacy section -- we only consume it here.
        is_private = False
        try:
            user_doc = firestore_db.collection("users").document(user_id).get()
            if user_doc.exists:
                is_private = bool((user_doc.to_dict() or {}).get("isPrivate", False))
        except Exception as e:
            print(f"Story mint {story_id}: isPrivate read failed, defaulting to public: {e}")

        # 2. Pin the already-compressed media, then the metadata JSON.
        #    pin_metadata_to_ipfs sets image = gateway URL, and for video
        #    also animation_url + media_type (server.py:876).
        image_ipfs_url = pin_file_to_ipfs(media_b64, media_type=media_type)
        metadata_ipfs_url = pin_metadata_to_ipfs(
            image_ipfs_url,
            "AuthenSnap Story",
            description="Story minted on AuthenSnap",
            media_type=media_type,
        )
        print(f"Story {story_id}: media {image_ipfs_url}, metadata {metadata_ipfs_url}")

        # 3. Mint on-chain -- serialized with every other tx via tx_lock.
        user_id_hash = compute_user_id_hash(user_id)
        mint_fn = contract.functions.mintToVirtual(user_id_hash, metadata_ipfs_url)
        tx_hash, receipt = send_contract_transaction(mint_fn, 500000)
        token_id = extract_virtual_mint_token_id(receipt, contract)
        print(f"Story {story_id}: minted tokenId {token_id}")

        # 4. Patch the story doc; skip silently if it no longer exists
        #    (expired/cleaned up, or the client never wrote it).
        stored_ipfs_url = encrypt_url(image_ipfs_url) if is_private else image_ipfs_url
        story_ref = firestore_db.collection("stories").document(story_id)
        if not story_ref.get().exists:
            print(f"Story {story_id}: doc already deleted, skipping patch")
            return
        try:
            story_ref.update(
                {
                    "tokenId": token_id,
                    "transactionHash": tx_hash.hex(),
                    "isPrivate": is_private,
                    "ipfsUrl": stored_ipfs_url,
                    "mintedAt": datetime.now(timezone.utc),
                }
            )
        except NotFound:
            print(f"Story {story_id}: doc deleted mid-patch, skipping")
    except Exception as e:
        print(f"Story mint failed for {story_id} (story remains ephemeral): {e}")


def _csam_screen_or_reject(
    raw_bytes, content_type, context, generic_message, generic_status=400,
    existing_blob_path=None,
):
    """Shared CSAM screening gate for the non-mint upload routes (story,
    avatar, studio, stitch): screens `raw_bytes` and, on a known match (or a
    provider error under CSAM_FAIL_MODE=closed), returns the (response,
    status) tuple the caller should return immediately -- call this BEFORE
    any GCS write so nothing has been persisted at that point.

    `existing_blob_path`: pass this when `raw_bytes` already sit at this path
    in `gcs_bucket` (as the correct content-type) so the webpurify adapter
    signs that object directly instead of uploading a redundant
    csam-screen-tmp/ copy.

    Returns (guard, ticket_id):
      `guard` is None when the caller should proceed normally (verdict
      "clear", "pending", or a provider "error" under CSAM_FAIL_MODE=open,
      logged CRITICALLY), or the (response, status) tuple to return
      immediately on a match / fail-closed error.
      `ticket_id` is the csamScreenTickets doc id when verdict is "pending",
      else None -- callers that don't know their final tokenId/mediaPath
      yet (avatar, stitch) use this to attach_ticket_linkage once it IS
      known, the same way run_mint_pipeline attaches tokenId post-mint.

    No-op (always returns (None, None) without any network/GCS call) when
    csam_screening.CSAM_SCREEN_PROVIDER == "disabled".
    """
    if not csam_screening.is_enabled():
        return None, None

    media_type = "video" if content_type.startswith("video") else "image"
    try:
        if media_type == "video":
            result = csam_screening.screen_video_bytes(
                raw_bytes, content_type, context,
                gcs_bucket=gcs_bucket, sign_url_fn=_csam_sign_url,
            )
        else:
            result = csam_screening.screen_image_bytes(
                raw_bytes, content_type, context,
                gcs_bucket=gcs_bucket, sign_url_fn=_csam_sign_url,
                existing_blob_path=existing_blob_path,
            )
    except Exception as e:
        # Mirrors _csam_screen_mint_item: a screening-side exception is not
        # itself a CSAM verdict. Routes using this helper already have their
        # own try/except around the surrounding upload logic in most cases,
        # but this helper must not be the thing that turns a setup bug into
        # an unhandled 500 either.
        print(f"[csam] {context.get('source')} screening raised a non-CSAM error: {e}")
        result = csam_screening.ScreenResult(
            verdict="error", provider="unknown", provider_ref={"reason": str(e)}
        )

    if result.verdict == "known_match":
        csam_screening.handle_match(
            firestore_db, gcs_client, raw_bytes, content_type, result, context,
            send_admin_alert_fn=_csam_notify_admins,
        )
        return (jsonify({"error": generic_message}), generic_status), None
    if result.verdict == "error":
        if csam_screening.should_fail_closed():
            print(f"[csam] {context.get('source')} screen error, failing CLOSED: {result.provider_ref}")
            return (jsonify({"error": generic_message}), generic_status), None
        print(f"[csam][CRITICAL] {context.get('source')} screen error, failing OPEN (proceeding): {result.provider_ref}")
        return None, None
    if result.verdict == "pending":
        ticket_id = csam_screening.write_pending_ticket(firestore_db, result, context)
        return None, ticket_id
    return None, None  # "clear"


def _story_upload_from_gcs(data):
    """
    GCS variant of /story-upload: the client has already uploaded the
    (pre-compressed) story video to stories/{userId}/{storyId}.mp4 via
    /mint/upload-url (objectKind "story"), so this skips the base64 decode
    and server-side compress_video -- it only needs to run moderation on
    the real bytes and kick off the same background mint used by the
    base64 path. Response shape matches the existing endpoint exactly.
    """
    user_id = data.get("userId")
    story_id = data.get("storyId")
    media_type = data.get("mediaType", "video")

    uid = verify_firebase_token(request)
    if not uid or uid != user_id:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not gcs_bucket:
        return jsonify({"error": "Storage not configured"}), 500

    # Combined mint-action counter (every story is minted -- see
    # mint_story_nft_background below): checked before the download/screen/
    # mint work, not inside the background thread, so the client gets an
    # immediate 429 instead of a silently-dropped mint.
    try:
        rate_limiting.check_mint_limit(firestore_db, fb_firestore, user_id)
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    blob = gcs_bucket.blob(story_object_path(user_id, story_id))
    if not blob.exists():
        return jsonify({"error": "Uploaded story not found"}), 400

    hq_bytes = blob.download_as_bytes()

    # CSAM screen. Unlike the base64 path below, the client already uploaded
    # these bytes directly to GCS (via /mint/upload-url) before this request
    # -- on a match, delete that blob immediately rather than leaving it in
    # the main bucket, in addition to the quarantine copy handle_match makes.
    # mediaPath is already known (it's literally the blob we just read), so a
    # "pending" ticket can locate this media later without any post-hoc patch.
    story_media_path = f"/media/{story_object_path(user_id, story_id)}"
    guard, _ticket_id = _csam_screen_or_reject(
        hq_bytes, "video/mp4",
        {"uid": user_id, "source": "story", "storyId": story_id, "mediaPath": story_media_path},
        "Upload could not be processed.",
    )
    if guard is not None:
        try:
            blob.delete()
        except Exception as e:
            print(f"[csam] failed to delete already-uploaded story blob: {e}")
        return guard

    analysis = analyze_video(hq_bytes)
    media_path = f"/media/{story_object_path(user_id, story_id)}"

    # Fire-and-forget NFT mint, matching the base64 path below: flagged
    # content is still minted (marked flagged/pending for moderation
    # review) rather than deleted -- see mint_story_nft_background and the
    # analogous /mint flow (server.py save_post_server), neither of which
    # delete media on a flag.
    threading.Thread(
        target=mint_story_nft_background,
        args=(
            story_id,
            user_id,
            base64.b64encode(hq_bytes).decode("utf-8"),
            media_type,
        ),
        daemon=True,
    ).start()

    return jsonify({
        "storyId": story_id,
        "mediaPath": media_path,
        "mediaType": media_type,
        "flagged": analysis.get("flagged", False),
        "flagReason": analysis.get("reason", ""),
    })


@app.route("/story-upload", methods=["POST"])
def story_upload():
    """
    POST endpoint to upload ephemeral story media to GCS.
    Body: { image: <base64>, userId, mediaType: "photo"|"video" }
    No IPFS pin, no NFT mint -- stories are not minted.
    Returns { storyId, mediaPath, mediaType, flagged, flagReason }.

    Also accepts the GCS variant: { storyId, userId, mediaType: "video",
    source: "gcs" } for media the client already uploaded directly to GCS
    via /mint/upload-url (objectKind "story") -- see _story_upload_from_gcs.
    """
    data = request.get_json()
    if data and data.get("source") == "gcs":
        return _story_upload_from_gcs(data)
    if not data or "image" not in data or "userId" not in data:
        return jsonify({"error": "Missing image or userId in request body"}), 400

    base64_media = data["image"]
    user_id = data["userId"]
    media_type = data.get("mediaType", "photo")

    err = _require_uid(user_id)
    if err:
        return err

    # Combined mint-action counter (every story is minted -- see
    # mint_story_nft_background below): checked before decode/compress/
    # screen, not inside the background thread, so the client gets an
    # immediate 429 instead of a silently-dropped mint.
    try:
        rate_limiting.check_mint_limit(firestore_db, fb_firestore, user_id)
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    raw_bytes = base64.b64decode(base64_media)
    story_id = str(uuid.uuid4())

    # ext/content_type are fully determined by media_type (identical in both
    # the compression try/except branches below), so they -- and therefore
    # the final blob_path/mediaPath -- are knowable before screening even
    # runs. Passing mediaPath in the ticket context up front means a
    # "pending" verdict never needs a post-hoc linkage patch for this path.
    ext, content_type = ("mp4", "video/mp4") if media_type == "video" else ("jpg", "image/jpeg")
    blob_path = f"stories/{user_id}/{story_id}.{ext}"
    media_path = f"/media/{blob_path}"

    guard, _ticket_id = _csam_screen_or_reject(
        raw_bytes, content_type,
        {"uid": user_id, "source": "story", "storyId": story_id, "mediaPath": media_path},
        "Upload could not be processed.",
    )
    if guard is not None:
        return guard

    try:
        if media_type == "video":
            hq_bytes = compress_video(raw_bytes, target_height=1080, max_fps=60)
        else:
            hq_base64 = compress_image(base64_media, target_width=1080)
            hq_bytes = base64.b64decode(hq_base64)
    except Exception as e:
        print(f"Story compression failed, using original: {e}")
        hq_bytes = raw_bytes

    if media_type == "video":
        analysis = analyze_video(raw_bytes)
    else:
        analysis = analyze_image(base64_media)

    if not gcs_bucket:
        return jsonify({"error": "Storage not configured"}), 500

    try:
        blob = gcs_bucket.blob(blob_path)
        blob.upload_from_string(hq_bytes, content_type=content_type)
    except Exception as e:
        print(f"Story GCS upload failed: {e}")
        return jsonify({"error": f"Error uploading story: {e}"}), 500

    # Fire-and-forget NFT mint. The response below returns immediately; the
    # daemon thread pins + mints + patches stories/{storyId} on its own time.
    threading.Thread(
        target=mint_story_nft_background,
        args=(
            story_id,
            user_id,
            base64.b64encode(hq_bytes).decode("utf-8"),
            media_type,
        ),
        daemon=True,
    ).start()

    return jsonify({
        "storyId": story_id,
        "mediaPath": media_path,
        "mediaType": media_type,
        "flagged": analysis.get("flagged", False),
        "flagReason": analysis.get("reason", ""),
    })


@app.route("/avatar-upload", methods=["POST"])
def avatar_upload():
    """
    Upload a cropped profile image (avatar or cover) to GCS -- the same bucket
    as all other media. Replaces the old client Firebase Storage path.
    Body: { image: <base64>, shape: "circle"|"cover" }. Returns { mediaPath }.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not gcs_bucket:
        return jsonify({"error": "Storage not configured"}), 500

    data = request.get_json(silent=True) or {}
    base64_media = data.get("image")
    shape = data.get("shape", "circle")
    if not base64_media:
        return jsonify({"error": "Missing image"}), 400
    if shape not in ("circle", "cover"):
        return jsonify({"error": "Invalid shape"}), 400

    # Decode for screening only when the feature is enabled -- the rest of
    # this route works off the base64 string, so eager decoding here would be
    # pure wasted work (and an unhandled binascii.Error) in dark mode.
    guard, ticket_id = (None, None)
    if csam_screening.is_enabled():
        try:
            screen_bytes = base64.b64decode(base64_media)
        except Exception:
            return jsonify({"error": "Upload could not be processed."}), 400
        guard, ticket_id = _csam_screen_or_reject(
            screen_bytes, "image/jpeg",
            {"uid": uid, "source": "avatar", "shape": shape},
            "Upload could not be processed.",
        )
    if guard is not None:
        return guard

    try:
        hq_base64 = compress_image(base64_media, target_width=1080)
        hq_bytes = base64.b64decode(hq_base64)
    except Exception as e:
        print(f"Avatar compression failed, using original: {e}")
        hq_bytes = base64.b64decode(base64_media)

    try:
        ts = int(datetime.now(timezone.utc).timestamp() * 1000)
        blob_path = f"avatars/{uid}/{shape}-{ts}.jpg"
        blob = gcs_bucket.blob(blob_path)
        blob.upload_from_string(hq_bytes, content_type="image/jpeg")
        media_path = f"/media/{blob_path}"
    except Exception as e:
        print(f"Avatar GCS upload failed: {e}")
        return jsonify({"error": f"Error uploading avatar: {e}"}), 500

    # The final filename (hence mediaPath) wasn't known at screening time
    # (it includes a write-time timestamp) -- now that it is, attach it to
    # any "pending" ticket so /csam/sweep can locate (and delete) this exact
    # object if the async review later resolves to a match.
    if ticket_id:
        csam_screening.attach_ticket_linkage(firestore_db, ticket_id, mediaPath=media_path)

    return jsonify({"mediaPath": media_path})


def story_blob_path(media_path: str) -> str:
    """GCS blob path for a story's media, from its stored mediaPath."""
    return media_path.replace("/media/", "", 1)


def is_story_owner(story_data: dict, uid: str) -> bool:
    """True iff uid is non-empty and owns the story."""
    return bool(uid) and story_data.get("userId") == uid


@app.route("/cleanup-expired-stories", methods=["POST"])
def cleanup_expired_stories():
    """
    Expired stories are now retained (owner-only, surfaced in the profile
    Stories tab) rather than hard-deleted. This endpoint is kept for the
    existing Cloud Scheduler call but is now a no-op. Permanent deletion
    is explicit via /delete-story, and account deletion still sweeps a
    user's stories.
    """
    if not CLEANUP_SECRET or request.headers.get("X-Cleanup-Secret") != CLEANUP_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    # Stories are now retained after expiry (owner-only, surfaced in the
    # profile Stories tab). Expiry no longer deletes anything; the client
    # tray query filters expired stories out (expiresAt > now). Permanent
    # deletion is explicit via /delete-story, and account deletion still
    # sweeps a user's stories.
    return jsonify({"deletedCount": 0, "retained": True})


@app.route("/delete-story", methods=["POST"])
def delete_story():
    """
    Permanently delete one of the caller's own stories: GCS blob + the
    views subcollection + the Firestore doc. Requires a Firebase ID token;
    only the story owner may delete it.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    story_id = data.get("storyId")
    if not story_id:
        return jsonify({"error": "storyId is required"}), 400

    story_ref = firestore_db.collection("stories").document(story_id)
    snapshot = story_ref.get()
    if not snapshot.exists:
        return jsonify({"error": "Story not found"}), 404

    story_data = snapshot.to_dict()
    if not is_story_owner(story_data, uid):
        return jsonify({"error": "Forbidden"}), 403

    try:
        blob_path = story_blob_path(story_data.get("mediaPath", ""))
        if gcs_bucket and blob_path:
            blob = gcs_bucket.blob(blob_path)
            if blob.exists():
                blob.delete()

        for view_doc in story_ref.collection("views").stream():
            view_doc.reference.delete()

        story_ref.delete()
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({"success": True})


_TYPE_TO_GROUP = {
    "like": "likes",
    "comment": "comments",
    "reply": "comments",
    "comment_like": "comments",
    "mention": "mentions",
    "follow": "follows",
    "collect": "collects",
    "dm": "dms",
}


def group_for_type(ntype: str):
    """Preference group a notification type belongs to, or None if unknown."""
    return _TYPE_TO_GROUP.get(ntype)


def pref_allows(prefs: dict, ntype: str) -> bool:
    """True if the recipient's prefs permit this type. Missing key = enabled."""
    group = group_for_type(ntype)
    if group is None:
        return False
    return prefs.get(group, True) is not False


def _push_copy(ntype: str, actor_name: str) -> str:
    """Notification body text for a type. Title is the app name (OS-provided)."""
    return {
        "like": f"{actor_name} liked your photo",
        "comment": f"{actor_name} commented on your photo",
        "reply": f"{actor_name} replied to you",
        "comment_like": f"{actor_name} liked your comment",
        "follow": f"{actor_name} started following you",
        "collect": f"{actor_name} collected your photo",
        "mention": f"{actor_name} mentioned you",
        "dm": f"{actor_name} sent you a message",
    }.get(ntype, f"{actor_name} sent you a notification")


def _unread_badge_count(user_id):
    """The app-icon badge count, matching what the app shows in its Activity tray
    (`useNotifications().unreadCount`): unread NON-DM notification docs + unread DM
    threads. DM notification *docs* are excluded — the client drops them and derives
    DM activity from the threads themselves, so counting the per-message dm docs would
    over-count. Returns None on failure (leave the badge unchanged)."""
    if not firestore_db:
        return None
    try:
        notifs = (
            firestore_db.collection("users")
            .document(user_id)
            .collection("notifications")
            .where("readAt", "==", None)
            .get()
        )
        notif_count = sum(1 for d in notifs if (d.to_dict() or {}).get("type") != "dm")

        threads = (
            firestore_db.collection("dmThreads")
            .where("participantIds", "array_contains", user_id)
            .get()
        )
        thread_count = 0
        for t in threads:
            td = t.to_dict() or {}
            last_sender = td.get("lastSenderId")
            if not last_sender or last_sender == user_id:
                continue  # no messages, or the last one is the user's own
            last_msg = td.get("lastMessageAt")
            last_read = (td.get("lastReadAt") or {}).get(user_id)
            if last_msg is not None and (last_read is None or last_read < last_msg):
                thread_count += 1

        return notif_count + thread_count
    except Exception as e:
        print(f"[push] badge-count failed user={user_id}: {e}")
        return None


@app.route("/push/notify", methods=["POST"])
def push_notify():
    """
    Send a push to the recipient's iOS devices for one notification event.
    Called fire-and-forget by the actor's client right after it writes the
    in-app notification doc. Enforces the recipient's per-group preference.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    recipient_id = data.get("recipientId")
    ntype = data.get("type")
    print(f"[push] notify recipient={recipient_id} type={ntype} actor={uid}")
    # The actor is ALWAYS the authenticated caller. Trusting a client-supplied
    # actorId would let any authenticated user spoof a push as someone else
    # (e.g. "<other user> liked your photo"). A mismatch is a spoof attempt.
    actor_id = data.get("actorId")
    if actor_id is not None and actor_id != uid:
        return jsonify({"error": "Forbidden: actor must be the authenticated user"}), 403
    actor_id = uid
    if not recipient_id or not ntype:
        return jsonify({"error": "recipientId and type are required"}), 400
    if recipient_id == actor_id:
        return jsonify({"sent": 0, "skipped": "self"})

    # Preference gate.
    recipient_snap = firestore_db.collection("users").document(recipient_id).get()
    recipient = recipient_snap.to_dict() if recipient_snap.exists else {}
    if not pref_allows(recipient.get("notificationPrefs", {}) or {}, ntype):
        print(f"[push] skipped: pref_off recipient={recipient_id} type={ntype}")
        return jsonify({"sent": 0, "skipped": "pref_off"})

    # Tokens.
    tokens_ref = firestore_db.collection("users").document(recipient_id).collection("pushTokens")
    token_docs = list(tokens_ref.stream())
    if not token_docs:
        print(f"[push] no tokens for recipient={recipient_id} — device never registered")
        return jsonify({"sent": 0})

    # Actor display name.
    actor_name = "Someone"
    if actor_id:
        actor_snap = firestore_db.collection("users").document(actor_id).get()
        if actor_snap.exists:
            actor_name = actor_snap.to_dict().get("username") or actor_name

    body = _push_copy(ntype, actor_name)
    payload = {k: str(v) for k, v in {
        "type": ntype,
        "actorId": actor_id,
        "postId": data.get("postId"),
        "threadId": data.get("threadId"),
        "commentId": data.get("commentId"),
    }.items() if v is not None}

    # App-icon badge = the recipient's in-app Activity unread total (see
    # _unread_badge_count) so the red number matches what the app shows.
    badge_count = _unread_badge_count(recipient_id)

    messages = [
        messaging.Message(
            token=d.id,
            notification=messaging.Notification(title="Glas", body=body),
            data=payload,
            apns=messaging.APNSConfig(
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(sound="default", badge=badge_count)
                ),
            ),
        )
        for d in token_docs
    ]

    resp = messaging.send_each(messages)

    pruned = 0
    for i, r in enumerate(resp.responses):
        if not r.success:
            exc = r.exception
            # Log the REAL reason a send failed. A ThirdPartyAuthError /
            # APNS auth failure here almost always means the APNs Auth Key
            # (.p8) is missing or misconfigured in the Firebase console for
            # this project (Project Settings -> Cloud Messaging -> Apple).
            print(
                f"[push] send failed recipient={recipient_id} "
                f"exc={type(exc).__name__}: {exc}"
            )
            # Unregistered / invalid token -> remove it.
            if isinstance(exc, (messaging.UnregisteredError, ValueError)) or "not a valid FCM" in str(exc):
                token_docs[i].reference.delete()
                pruned += 1

    print(
        f"[push] done recipient={recipient_id} type={ntype} "
        f"tokens={len(messages)} sent={resp.success_count} pruned={pruned}"
    )
    return jsonify({"sent": resp.success_count, "pruned": pruned})


@app.route("/push/sync-badge", methods=["POST"])
def push_sync_badge():
    """Silently set the CALLER's own app-icon badge to their current in-app unread total.
    The server can't otherwise observe an in-app read, so the client calls this after it
    marks notifications / DM threads read — keeping the red badge consistent with the
    in-app count. Sends a content-available push with NO alert or sound to the caller's
    own devices (they aren't notified of their own read; iOS just applies the badge)."""
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    badge_count = _unread_badge_count(uid)
    if badge_count is None:
        return jsonify({"sent": 0, "skipped": "count_failed"})

    tokens_ref = firestore_db.collection("users").document(uid).collection("pushTokens")
    token_docs = list(tokens_ref.stream())
    if not token_docs:
        return jsonify({"sent": 0, "badge": badge_count})

    messages = [
        messaging.Message(
            token=d.id,
            apns=messaging.APNSConfig(
                # Silent, low-priority background push: content-available lets iOS apply
                # the badge without showing an alert or playing a sound.
                headers={"apns-priority": "5", "apns-push-type": "background"},
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(badge=badge_count, content_available=True)
                ),
            ),
        )
        for d in token_docs
    ]
    resp = messaging.send_each(messages)

    pruned = 0
    for i, r in enumerate(resp.responses):
        if not r.success:
            exc = r.exception
            if isinstance(exc, (messaging.UnregisteredError, ValueError)) or "not a valid FCM" in str(exc):
                token_docs[i].reference.delete()
                pruned += 1
    print(f"[push] sync-badge uid={uid} badge={badge_count} sent={resp.success_count} pruned={pruned}")
    return jsonify({"sent": resp.success_count, "badge": badge_count, "pruned": pruned})


@app.route("/studio-items", methods=["GET"])
def list_studio_items():
    """
    List the current user's private studio gallery items.
    Requires Firebase ID token in Authorization header.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    try:
        docs = (
            firestore_db.collection("users")
            .document(uid)
            .collection("studioItems")
            .order_by("createdAt", direction="DESCENDING")
            .stream()
        )
        items = []
        for item_doc in docs:
            data = item_doc.to_dict() or {}
            items.append(
                {
                    "id": item_doc.id,
                    "type": data.get("type", "video"),
                    "filename": data.get("filename", ""),
                    "mediaPath": data.get("mediaPath", ""),
                    "thumbnailPath": data.get("thumbnailPath", ""),
                    "durationMs": data.get("durationMs", 0),
                    "createdAt": data.get("createdAtMs", 0),
                    "source": data.get("source", "recorded"),
                    "parentIds": data.get("parentIds"),
                    "fileSizeBytes": data.get("fileSizeBytes", 0),
                }
            )
        return jsonify({"items": items})
    except Exception as e:
        print(f"Studio list failed: {e}")
        return jsonify({"error": f"Error listing studio items: {e}"}), 500


@app.route("/studio-upload", methods=["POST"])
def studio_upload():
    """
    Upload a private studio gallery item to GCS and save metadata to Firestore.
    Requires Firebase ID token in Authorization header.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    if not gcs_bucket:
        return jsonify({"error": "Storage not configured"}), 500

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    is_multipart = bool(request.files)
    data = request.form if is_multipart else request.get_json()
    media_file = request.files.get("media") if is_multipart else None

    if not data:
        return jsonify({"error": "Missing request body"}), 400
    if is_multipart and not media_file:
        return jsonify({"error": "Missing media file"}), 400
    if not is_multipart and "media" not in data:
        return jsonify({"error": "Missing media in request body"}), 400

    media_type = data.get("mediaType", "video")
    if media_type not in ["photo", "video"]:
        return jsonify({"error": "mediaType must be photo or video"}), 400

    item_id = str(uuid.uuid4())
    ext, content_type = ("mp4", "video/mp4") if media_type == "video" else ("jpg", "image/jpeg")
    filename = f"{item_id}.{ext}"
    blob_path = f"studio/{uid}/{filename}"
    media_path = f"/media/{blob_path}"

    try:
        media_bytes = media_file.read() if media_file else base64.b64decode(data["media"])

        # blob_path/mediaPath are already known at this point (deterministic
        # from item_id/media_type, computed above the upload), so a "pending"
        # ticket can locate this exact object later without a post-hoc patch.
        guard, _ticket_id = _csam_screen_or_reject(
            media_bytes, content_type,
            {"uid": uid, "source": "studio", "itemId": item_id, "mediaPath": media_path},
            "Upload could not be processed.",
        )
        if guard is not None:
            return guard

        media_blob = gcs_bucket.blob(blob_path)
        media_blob.upload_from_string(media_bytes, content_type=content_type)

        thumbnail_path = ""
        thumbnail_file = request.files.get("thumbnail") if is_multipart else None
        thumbnail_base64 = data.get("thumbnail") if not is_multipart else None
        if thumbnail_file or thumbnail_base64:
            thumbnail_bytes = thumbnail_file.read() if thumbnail_file else base64.b64decode(thumbnail_base64)
            thumbnail_blob_path = f"studio/{uid}/thumbnails/{item_id}.jpg"
            thumbnail_blob = gcs_bucket.blob(thumbnail_blob_path)
            thumbnail_blob.upload_from_string(thumbnail_bytes, content_type="image/jpeg")
            thumbnail_path = f"/media/{thumbnail_blob_path}"
        elif media_type == "photo":
            thumbnail_path = media_path

        now = datetime.now(timezone.utc)
        now_ms = int(now.timestamp() * 1000)
        parent_ids = data.get("parentIds")
        if isinstance(parent_ids, str):
            try:
                parent_ids = json.loads(parent_ids)
            except Exception:
                parent_ids = None
        item = {
            "type": media_type,
            "filename": filename,
            "mediaPath": media_path,
            "thumbnailPath": thumbnail_path,
            "durationMs": int(data.get("durationMs") or 0),
            "createdAt": now,
            "createdAtMs": now_ms,
            "source": data.get("source", "recorded"),
            "parentIds": parent_ids,
            "fileSizeBytes": int(data.get("fileSizeBytes") or len(media_bytes)),
        }
        (
            firestore_db.collection("users")
            .document(uid)
            .collection("studioItems")
            .document(item_id)
            .set(item)
        )

        return jsonify(
            {
                "id": item_id,
                "type": item["type"],
                "filename": item["filename"],
                "mediaPath": item["mediaPath"],
                "thumbnailPath": item["thumbnailPath"],
                "durationMs": item["durationMs"],
                "createdAt": item["createdAtMs"],
                "source": item["source"],
                "parentIds": item["parentIds"],
                "fileSizeBytes": item["fileSizeBytes"],
            }
        )
    except Exception as e:
        print(f"Studio upload failed: {e}")
        return jsonify({"error": f"Error uploading studio item: {e}"}), 500


@app.route("/studio-items/<item_id>", methods=["DELETE"])
def delete_studio_item(item_id):
    """
    Delete a private studio gallery item and its GCS blobs.
    Requires Firebase ID token in Authorization header.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    item_ref = (
        firestore_db.collection("users")
        .document(uid)
        .collection("studioItems")
        .document(item_id)
    )
    item_doc = item_ref.get()
    if not item_doc.exists:
        return jsonify({"success": True})

    data = item_doc.to_dict() or {}
    paths = {
        path
        for path in [data.get("mediaPath"), data.get("thumbnailPath")]
        if path
    }
    for media_path in paths:
        blob_path = media_path.replace("/media/", "", 1)
        try:
            if gcs_bucket and blob_path:
                blob = gcs_bucket.blob(blob_path)
                if blob.exists():
                    blob.delete()
        except Exception as e:
            print(f"Studio blob delete failed for {blob_path}: {e}")

    item_ref.delete()
    return jsonify({"success": True})


@app.route("/export", methods=["POST"])
def export_token():
    """
    POST endpoint to export a token from virtual wallet to a real address.
    Body: { userId, tokenId, toAddress }
    """
    data = request.get_json()
    if (
        not data
        or "userId" not in data
        or "tokenId" not in data
        or "toAddress" not in data
    ):
        return jsonify({"error": "Missing userId, tokenId, or toAddress"}), 400

    user_id = data["userId"]
    err = _require_uid(user_id)
    if err:
        return err
    token_id = int(data["tokenId"])
    to_address = data["toAddress"]

    try:
        recipient = Web3.to_checksum_address(to_address)
    except Exception as e:
        return jsonify({"error": "Invalid toAddress format"}), 400

    try:
        rate_limiting.check_token_tx_limit(firestore_db, fb_firestore, user_id, "export")
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    try:
        user_id_hash = compute_user_id_hash(user_id)

        export_fn = contract.functions.exportToken(user_id_hash, token_id, recipient)
        tx_hash, receipt = send_contract_transaction(export_fn, 200000)

        return jsonify(
            {
                "success": True,
                "transaction_hash": tx_hash.hex(),
                "token_id": token_id,
                "exported_to": recipient,
                "receipt": make_json_serializable(receipt),
            }
        )
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Export error: {e}")
        return jsonify({"error": f"Error exporting token: {e}"}), 500


@app.route("/transfer-post", methods=["POST"])
def transfer_post():
    """
    POST endpoint to transfer a virtual NFT from one user to another.
    Body: { fromUserId, toUserId, tokenId }
    """
    data = request.get_json()
    if (
        not data
        or "fromUserId" not in data
        or "toUserId" not in data
        or "tokenId" not in data
    ):
        return jsonify({"error": "Missing fromUserId, toUserId, or tokenId"}), 400

    from_user_id = data["fromUserId"]
    to_user_id = data["toUserId"]
    token_id = int(data["tokenId"])
    to_user_email = data.get("toUserEmail")

    err = _require_uid(from_user_id)
    if err:
        return err

    try:
        rate_limiting.check_token_tx_limit(
            firestore_db, fb_firestore, from_user_id, "transfer_post"
        )
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    try:
        from_hash = compute_user_id_hash(from_user_id)
        to_hash = compute_user_id_hash(to_user_id)

        transfer_fn = contract.functions.transferVirtual(from_hash, to_hash, token_id)
        tx_hash, receipt = send_contract_transaction(transfer_fn, 200000)

        if firestore_db:
            firestore_db.collection("posts").document(str(token_id)).set(
                {"userId": to_user_id, "userEmail": to_user_email or ""}, merge=True
            )

        return jsonify(
            {
                "success": True,
                "transaction_hash": tx_hash.hex(),
                "token_id": token_id,
                "from_user_id": from_user_id,
                "to_user_id": to_user_id,
                "receipt": make_json_serializable(receipt),
            }
        )
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Transfer error: {e}")
        return jsonify({"error": f"Error transferring post: {e}"}), 500


@app.route("/import", methods=["POST"])
def import_token():
    """
    POST endpoint to import a token from a real address into a virtual wallet.
    The token must be approved for the contract first.
    Body: { userId, tokenId }
    """
    data = request.get_json()
    if not data or "userId" not in data or "tokenId" not in data:
        return jsonify({"error": "Missing userId or tokenId"}), 400

    user_id = data["userId"]
    err = _require_uid(user_id)
    if err:
        return err
    token_id = int(data["tokenId"])

    try:
        rate_limiting.check_token_tx_limit(firestore_db, fb_firestore, user_id, "import")
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    try:
        user_id_hash = compute_user_id_hash(user_id)

        import_fn = contract.functions.importToken(user_id_hash, token_id)
        tx_hash, receipt = send_contract_transaction(import_fn, 200000)

        return jsonify(
            {
                "success": True,
                "transaction_hash": tx_hash.hex(),
                "token_id": token_id,
                "user_id": user_id,
                "receipt": make_json_serializable(receipt),
            }
        )
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Import error: {e}")
        return jsonify({"error": f"Error importing token: {e}"}), 500


# ============================================================
# Token (ERC20) Endpoints
# ============================================================


@app.route("/create-account", methods=["POST"])
def create_account():
    """
    POST endpoint to create a new user account with initial token balance.
    Body: { userId, referralCode? }
    Mints 10,000 tokens to the user's virtual wallet, assigns the new
    account its own referral code, and (if a valid referralCode was
    passed) links referredBy and credits the referrer +1 point.
    """
    data = request.get_json()
    if not data or "userId" not in data:
        return jsonify({"error": "Missing userId"}), 400

    user_id = data["userId"]
    submitted_referral_code = data.get("referralCode")

    uid = verify_firebase_token(request)
    if not uid or uid != user_id:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    response_data = {
        "success": True,
        "userId": user_id,
    }

    # Referral setup is additive and runs before token minting so a chain/RPC
    # failure cannot leave an otherwise-created Firebase user without a code.
    # It is idempotent: /create-account can be retried by the client and must
    # not generate a second referral code or double-credit a referrer.
    if firestore_db:
        try:
            user_doc = firestore_db.collection("users").document(user_id).get()
            user_data = user_doc.to_dict() if user_doc.exists else {}

            own_code, _ = ensure_referral_code(user_id, user_data)
            response_data["referralCode"] = own_code

            # referredBy / phoneVerified now live on the private rewards subdoc.
            rewards = _get_rewards(user_id)
            if "referredBy" in rewards:
                response_data["referralLinked"] = True
            elif rewards.get("phoneVerified") is True:
                referrer_id = redeem_referral_code(submitted_referral_code, user_id)
                response_data["referralLinked"] = referrer_id is not None
            else:
                # No verified phone yet -> no referral credit. This is the
                # anti-fraud gate: leaderboard points require a verified phone.
                response_data["referralLinked"] = False
        except Exception as e:
            print(f"Referral setup failed (non-blocking): {e}")

    response_data["tokensGranted"] = 10000

    try:
        if firestore_db:
            balance_ref = firestore_db.collection("tokenBalances").document(user_id)
            if not balance_ref.get().exists:
                # Signup grant is spend-only (Purchased) and OFF-CHAIN. earned=0.
                balance_ref.set({"purchasedBalance": 10000, "earnedBalance": 0})
                firestore_db.collection("tokenTransactions").document().set(
                    token_ledger_row(user_id, "purchased", 10000, "signup_grant")
                )

        return jsonify(response_data)
    except Exception as e:
        print(f"Create account error: {e}")
        return jsonify({"error": f"Error creating account: {e}"}), 500


@app.route("/phone/verify", methods=["POST"])
def phone_verify():
    """
    Record an SMS-verified phone number for the authenticated account and
    enforce one-account-per-phone.
    Authorization: Bearer <account id token> (the email/password account).
    Body: { phoneIdToken } — an ID token from a native phone sign-in whose
    verified phone_number we trust.
    """
    account_uid = verify_firebase_token(request)
    if not account_uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    data = request.get_json() or {}
    phone_id_token = data.get("phoneIdToken")
    if not phone_id_token:
        return jsonify({"error": "Missing phoneIdToken"}), 400

    try:
        phone_decoded = firebase_auth.verify_id_token(phone_id_token)
    except Exception:
        return jsonify({"error": "Invalid phone token"}), 401

    provider = (phone_decoded.get("firebase") or {}).get("sign_in_provider")
    raw_phone = phone_decoded.get("phone_number")
    phone_uid = phone_decoded.get("uid")
    if provider != "phone" or not raw_phone:
        return jsonify({"error": "Phone token is not a verified phone sign-in"}), 400

    e164 = normalize_phone_e164(raw_phone)
    if not e164:
        return jsonify({"error": "Unparseable phone number"}), 400

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    phone_hash = hash_phone_number(e164, PHONE_HASH_SALT)
    phone_ref = firestore_db.collection("phoneNumbers").document(phone_hash)
    rewards_ref = _rewards_ref(account_uid)

    transaction = firestore_db.transaction()

    @fb_firestore.transactional
    def claim(txn):
        snap = phone_ref.get(transaction=txn)
        if snap.exists:
            owner = snap.to_dict().get("uid")
            if owner and owner != account_uid:
                return False  # phone already registered to another account
        txn.set(phone_ref, {"uid": account_uid, "createdAt": SERVER_TIMESTAMP})
        txn.set(
            rewards_ref,
            {"phoneVerified": True, "phoneVerifiedAt": SERVER_TIMESTAMP},
            merge=True,
        )
        return True

    claimed = claim(transaction)
    if not claimed:
        return (
            jsonify(
                {"error": "This phone number is already in use by another account"}
            ),
            409,
        )

    # Delete the throwaway phone-only Firebase user so phone accounts don't
    # accumulate. Never delete the real account.
    if phone_uid and phone_uid != account_uid:
        try:
            firebase_auth.delete_user(phone_uid)
        except Exception as e:
            print(f"Could not delete throwaway phone user {phone_uid}: {e}")

    return jsonify({"ok": True})


@app.route("/posts/<token_id>/claim-points", methods=["POST"])
def claim_post_points(token_id):
    """
    Credit points for a post that has ACTUALLY been saved. The client calls this
    after it writes the post to Firestore. We verify the post exists and is owned
    by the caller, then credit (once/day per media type, idempotent, logged):
      - the poster: the server-computed value recorded in mintResults/<tokenId>
      - their referrer (if any): the referral-post bonus
    Safe to call repeatedly — daily/idempotent dedup means no double credit, so a
    lost-connection retry can't farm points.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    token_id = str(token_id)
    post_doc = firestore_db.collection("posts").document(token_id).get()
    if not post_doc.exists:
        return jsonify({"error": "Post not found"}), 404
    if post_doc.to_dict().get("userId") != uid:
        return jsonify({"error": "Not your post"}), 403

    mint_doc = firestore_db.collection("mintResults").document(token_id).get()
    if not mint_doc.exists:
        # Nothing to credit (post predates this system, or mint record missing).
        return jsonify({"credited": {"self": False, "referral": False}}), 200
    mint = mint_doc.to_dict()
    if mint.get("userId") != uid:
        return jsonify({"error": "Mint owner mismatch"}), 403

    media_type = mint.get("mediaType", "photo")
    duration_seconds = mint.get("durationSeconds")

    credited_self = credit_post_points(uid, media_type, duration_seconds, token_id) > 0
    credited_referral = False
    if post_point_value(media_type, duration_seconds) > 0:
        credited_referral = credit_referral_bonus(
            uid, "video" if media_type == "video" else "picture", token_id
        )

    return (
        jsonify({"credited": {"self": credited_self, "referral": credited_referral}}),
        200,
    )


@app.route("/posts/<token_id>", methods=["DELETE"])
def delete_post(token_id):
    """
    Delete a post the caller owns. Owner is verified server-side (defense in
    depth beyond Firestore rules). Recursively removes the post doc and its
    subcollections (likes, comments), and makes a best-effort unpin of the post's
    IPFS media/metadata (see unpin_post_media). The on-chain NFT is immutable and
    stays; earned points stay too (the pointTransactions ledger keeps the audit
    trail). IPFS deletion cannot be guaranteed once content has propagated.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    token_id = str(token_id)
    post_ref = firestore_db.collection("posts").document(token_id)
    snap = post_ref.get()
    if not snap.exists:
        return jsonify({"error": "Post not found"}), 404
    post_data = snap.to_dict() or {}
    if post_data.get("userId") != uid:
        return jsonify({"error": "Not your post"}), 403

    # Best-effort unpin BEFORE removing DB records (so we still have _ipfsKeys/urls).
    try:
        unpin_post_media(post_data)
    except Exception as e:
        print(f"[unpin] delete_post unpin failed (non-fatal): {e}")

    firestore_db.recursive_delete(post_ref)
    return jsonify({"success": True}), 200


@app.route("/referral/leaderboard", methods=["GET"])
def referral_leaderboard():
    """
    GET endpoint for the all-time referral points leaderboard.
    Query params: limit (default 50, capped at 100)
    Returns { leaderboard: [{ userId, displayName, points, rank }] }
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    limit = min(request.args.get("limit", 50, type=int), 100)

    try:
        # points now lives on users/{uid}/private/rewards, so rank via a
        # collection-group query over the "private" subcollection. This needs
        # a collection-group index on (private, points DESC).
        query = (
            firestore_db.collection_group("private")
            .order_by("points", direction="DESCENDING")
            .limit(limit)
        )
        leaderboard = []
        for rank, rewards_doc in enumerate(query.stream(), start=1):
            rewards = rewards_doc.to_dict() or {}
            # users/{uid}/private/rewards -> parent (private) -> parent (user doc)
            user_ref = rewards_doc.reference.parent.parent
            user_id = user_ref.id
            user_snap = user_ref.get()
            data = user_snap.to_dict() if user_snap.exists else {}
            # Never expose email/PII on this public endpoint: label with the
            # public username/displayName only (clients resolve their own
            # display via userInfo anyway), falling back to an opaque handle.
            display_name = (
                data.get("username")
                or data.get("displayName")
                or f"user_{user_id[:6]}"
            )
            leaderboard.append(
                {
                    "userId": user_id,
                    "displayName": display_name,
                    "points": rewards.get("points", 0),
                    "rank": rank,
                }
            )
        return jsonify({"leaderboard": leaderboard})
    except Exception as e:
        print(f"Leaderboard error: {e}")
        return jsonify({"error": f"Error fetching leaderboard: {e}"}), 500


# Ledger reasons that earn leaderboard points, surfaced as quests on the client.
POINT_SUMMARY_REASONS = (
    "post_photo",
    "post_video",
    "referral_signup",
    "referral_post_bonus",
)


@app.route("/points/summary", methods=["GET"])
def points_summary():
    """
    Authenticated per-user breakdown of earned points, aggregated from the
    pointTransactions ledger. Feeds the Quests screen's live counts (how many
    of each earning action the caller has completed). `points` is the
    authoritative running total from the user doc (the leaderboard value).

    Returns { points, photoPosts, videoPosts, signups, friendPostDays,
              pointsByReason: { <reason>: <summed delta> } }
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    try:
        total_points = _get_rewards(uid).get("points", 0)

        counts = {reason: 0 for reason in POINT_SUMMARY_REASONS}
        points_by = {reason: 0 for reason in POINT_SUMMARY_REASONS}
        ledger = firestore_db.collection("pointTransactions").where("userId", "==", uid)
        for doc in ledger.stream():
            data = doc.to_dict()
            reason = data.get("reason")
            if reason in counts:
                counts[reason] += 1
                points_by[reason] += data.get("delta", 0) or 0

        return jsonify(
            {
                "points": total_points,
                "photoPosts": counts["post_photo"],
                "videoPosts": counts["post_video"],
                "signups": counts["referral_signup"],
                "friendPostDays": counts["referral_post_bonus"],
                "pointsByReason": points_by,
            }
        )
    except Exception as e:
        print(f"[points/summary] error: {e}")
        return jsonify({"error": f"Error fetching points summary: {e}"}), 500


@app.route("/referral/code", methods=["POST"])
def ensure_current_user_referral_code():
    """
    Authenticated repair endpoint for the current user's referral code.
    Used by the mobile profile sheet so a missing legacy code can be fixed
    on demand without exposing the admin backfill endpoint to the client.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    try:
        user_doc = firestore_db.collection("users").document(uid).get()
        user_data = user_doc.to_dict() if user_doc.exists else {}
        code, created = ensure_referral_code(uid, user_data)

        rewards = _get_rewards(uid)
        if "points" not in rewards:
            _rewards_ref(uid).set({"points": 0}, merge=True)

        return jsonify(
            {
                "success": True,
                "referralCode": code,
                "points": rewards.get("points", 0),
                "created": created,
            }
        )
    except Exception as e:
        print(f"Ensure referral code error: {e}")
        return jsonify({"error": f"Error ensuring referral code: {e}"}), 500


@app.route("/backfill-referral-codes", methods=["POST"])
def backfill_referral_codes():
    """
    Maintenance endpoint to assign referral codes to existing users that
    predate the referral system or missed setup after a non-blocking signup
    failure. Auth uses the same shared secret header as story cleanup.
    Body: { dryRun?: bool, limit?: number }
    """
    if not CLEANUP_SECRET or request.headers.get("X-Cleanup-Secret") != CLEANUP_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    dry_run = bool(data.get("dryRun", False))
    limit = data.get("limit")
    if limit is not None:
        try:
            limit = max(1, min(int(limit), 1000))
        except (TypeError, ValueError):
            return jsonify({"error": "limit must be a number"}), 400

    users_query = firestore_db.collection("users")
    if limit:
        users_query = users_query.limit(limit)

    scanned_count = 0
    assigned_count = 0
    missing_count = 0
    errors = []

    for user_doc in users_query.stream():
        scanned_count += 1
        user_data = user_doc.to_dict() or {}
        rewards = _get_rewards(user_doc.id)
        if not rewards.get("referralCode"):
            missing_count += 1

        if dry_run:
            continue

        try:
            _code, created = ensure_referral_code(user_doc.id, user_data)
            if created:
                assigned_count += 1
            if "points" not in rewards:
                _rewards_ref(user_doc.id).set({"points": 0}, merge=True)
        except Exception as e:
            errors.append({"userId": user_doc.id, "error": str(e)})

    return jsonify(
        {
            "success": True,
            "dryRun": dry_run,
            "scannedCount": scanned_count,
            "missingCount": missing_count,
            "assignedCount": assigned_count,
            "errorCount": len(errors),
            "errors": errors,
        }
    )


@app.route("/token-balance/<user_id>", methods=["GET"])
def get_token_balance(user_id):
    """
    GET endpoint to check a user's token balance.
    Returns balance in human-readable units (not wei).
    """
    if not token_contract:
        return jsonify({"error": "Token contract not configured"}), 500

    try:
        user_id_hash = compute_user_id_hash(user_id)
        balance_wei = token_contract.functions.getVirtualBalance(user_id_hash).call()
        balance = w3.from_wei(balance_wei, "ether")

        return jsonify(
            {
                "userId": user_id,
                "balance": float(balance),
            }
        )
    except Exception as e:
        print(f"Token balance error: {e}")
        return jsonify({"error": f"Error fetching token balance: {e}"}), 500


@app.route("/sync-token-balance", methods=["POST"])
def sync_token_balance():
    """
    POST endpoint to sync a user's Firestore-ledger EARNED token balance to
    the blockchain.

    GAS_ABUSE_AUDIT-2026-11-25 finding #2: this used to mint an arbitrary
    CLIENT-SUPPLIED `additionalAmount` on-chain, unvalidated against any
    ledger, with no caller in any client (glass_mobile/moderation_client)
    ever actually calling it. The server now recomputes the mintable delta
    itself -- `tokenBalances.earnedBalance` (the only on-chain-eligible
    bucket; Purchased tokens are intentionally off-chain-only, same
    two-bucket model /withdraw-tokens enforces) minus the LIVE on-chain
    virtual balance -- and mints only that verified, non-negative delta. Any
    `additionalAmount` in the body is accepted for backward compatibility
    but IGNORED.
    Body: { userId }
    """
    if not token_contract:
        return jsonify({"error": "Token contract not configured"}), 500

    data = request.get_json(silent=True) or {}
    if "userId" not in data:
        return jsonify({"error": "Missing userId"}), 400

    user_id = data["userId"]
    err = _require_uid(user_id)
    if err:
        return err

    try:
        rate_limiting.check_sync_balance_limit(firestore_db, fb_firestore, user_id)
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    try:
        user_id_hash = compute_user_id_hash(user_id)

        # Serialize read->delta->mint (see sync_balance_lock comment): the
        # minted amount is derived from the on-chain balance read below, so a
        # concurrent sync must not read until this one's mint has landed.
        with sync_balance_lock:
            balance_doc = (
                firestore_db.collection("tokenBalances").document(user_id).get()
            )
            _purchased, earned = read_balances(
                balance_doc.to_dict() if balance_doc.exists else {}
            )

            on_chain_balance_wei = token_contract.functions.getVirtualBalance(
                user_id_hash
            ).call()
            on_chain_balance = float(w3.from_wei(on_chain_balance_wei, "ether"))

            delta = earned - on_chain_balance
            if delta <= 0:
                return jsonify(
                    {
                        "success": True,
                        "userId": user_id,
                        "syncedAmount": 0,
                        "message": "On-chain balance already up to date.",
                    }
                )

            amount_wei = w3.to_wei(delta, "ether")
            mint_fn = token_contract.functions.mintToVirtual(user_id_hash, amount_wei)
            tx_hash, _receipt = send_contract_transaction(mint_fn, 200000)

            firestore_db.collection("tokenBalances").document(user_id).set(
                {"lastOnChainBalance": earned}, merge=True
            )

        return jsonify(
            {
                "success": True,
                "userId": user_id,
                "syncedAmount": delta,
                "transaction_hash": tx_hash.hex(),
            }
        )
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Sync token balance error: {e}")
        return jsonify({"error": f"Error syncing token balance: {e}"}), 500


@app.route("/set-glas-price", methods=["POST"])
def set_glas_price():
    """
    POST endpoint for admin to set GLAS USD price.
    Body: { priceUsd }
    Admin-only (no app callers): gated behind X-Cleanup-Secret like the other
    maintenance endpoints — Firebase auth alone would let any signed-in user
    set the token price.
    """
    if not CLEANUP_SECRET or request.headers.get("X-Cleanup-Secret") != CLEANUP_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    if not glas_contract:
        return jsonify({"error": "Glas contract not configured"}), 500

    data = request.get_json()
    if not data or "priceUsd" not in data:
        return jsonify({"error": "Missing priceUsd"}), 400

    price_usd = float(data["priceUsd"])
    if price_usd <= 0:
        return jsonify({"error": "Price must be positive"}), 400

    try:
        price_wei = w3.to_wei(price_usd, "ether")

        price_fn = glas_contract.functions.setPrice(price_wei)
        tx_hash, receipt = send_contract_transaction(price_fn, 100000)

        return jsonify(
            {
                "success": True,
                "priceUsd": price_usd,
                "transaction_hash": tx_hash.hex(),
            }
        )
    except Exception as e:
        print(f"Set GLAS price error: {e}")
        return jsonify({"error": f"Error setting GLAS price: {e}"}), 500


@app.route("/glas-price", methods=["GET"])
def get_glas_price():
    """GET endpoint to return current GLAS price in USD."""
    if not glas_contract:
        return jsonify({"error": "Glas contract not configured"}), 500

    try:
        price_wei = glas_contract.functions.glasPriceUsd().call()
        price_usd = float(w3.from_wei(price_wei, "ether"))
        return jsonify({"glasPriceUsd": price_usd})
    except Exception as e:
        print(f"Get GLAS price error: {e}")
        return jsonify({"error": f"Error fetching GLAS price: {e}"}), 500


@app.route("/glas-balance/<user_id>", methods=["GET"])
def get_glas_balance(user_id):
    """GET endpoint to return user's virtual GLAS balance."""
    if not glas_contract:
        return jsonify({"error": "Glas contract not configured"}), 500

    try:
        user_id_hash = compute_user_id_hash(user_id)
        balance_wei = glas_contract.functions.getVirtualBalance(user_id_hash).call()
        balance = float(w3.from_wei(balance_wei, "ether"))
        return jsonify({"userId": user_id, "glasBalance": balance})
    except Exception as e:
        print(f"GLAS balance error: {e}")
        return jsonify({"error": f"Error fetching GLAS balance: {e}"}), 500


@app.route("/withdrawal-info/<user_id>", methods=["GET"])
def get_withdrawal_info(user_id):
    """GET endpoint to return withdrawal limits, conversion rate, and pool info."""
    if not glas_contract:
        return jsonify({"error": "Glas contract not configured"}), 500

    try:
        price_wei = glas_contract.functions.glasPriceUsd().call()
        glas_price_usd = float(w3.from_wei(price_wei, "ether"))

        pool_balance_wei = glas_contract.functions.getPoolBalance().call()
        pool_balance = float(w3.from_wei(pool_balance_wei, "ether"))

        withdrawn_today = get_daily_withdrawal_usd(user_id)
        remaining_usd = max(0, DAILY_WITHDRAWAL_CAP_USD - withdrawn_today)

        max_single_glas = pool_balance * POOL_DRAIN_CAP_PERCENT

        earned_balance = 0
        if firestore_db:
            _wb = firestore_db.collection("tokenBalances").document(user_id).get()
            _pur, earned_balance = read_balances(_wb.to_dict() if _wb.exists else {})

        return jsonify(
            {
                "dailyCapUsd": DAILY_WITHDRAWAL_CAP_USD,
                "withdrawnTodayUsd": withdrawn_today,
                "remainingUsd": remaining_usd,
                "glasPriceUsd": glas_price_usd,
                "feePercent": WITHDRAWAL_FEE_PERCENT,
                "maxSingleWithdrawalGlas": max_single_glas,
                "poolBalance": pool_balance,
                "earnedBalance": earned_balance,
                "earnedUsd": earned_balance / STABLE_TOKEN_USD_RATE,
            }
        )
    except Exception as e:
        print(f"Withdrawal info error: {e}")
        return jsonify({"error": f"Error fetching withdrawal info: {e}"}), 500


@app.route("/withdraw-tokens", methods=["POST"])
def withdraw_tokens():
    """
    POST endpoint to withdraw stable tokens by converting to GLAS.
    Burns stable tokens, credits GLAS from pool, optionally exports to real address.
    Body: { userId, amount, toAddress? }
    """
    if not token_contract:
        return jsonify({"error": "Token contract not configured"}), 500
    if not glas_contract:
        return jsonify({"error": "Glas contract not configured"}), 500

    data = request.get_json()
    if not data or "userId" not in data or "amount" not in data:
        return jsonify({"error": "Missing userId or amount"}), 400

    user_id = data["userId"]
    stable_amount = float(data["amount"])
    to_address = data.get("toAddress")

    err = _require_uid(user_id)
    if err:
        return err

    if stable_amount <= 0:
        return jsonify({"error": "Amount must be positive"}), 400

    # Validate optional toAddress
    recipient = None
    if to_address:
        try:
            recipient = Web3.to_checksum_address(to_address)
        except Exception:
            return jsonify({"error": "Invalid toAddress format"}), 400

    try:
        rate_limiting.check_withdraw_limit(firestore_db, fb_firestore, user_id)
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    try:
        user_id_hash = compute_user_id_hash(user_id)

        # 1. Calculate USD value: stable_amount / 1000
        usd_value = stable_amount / STABLE_TOKEN_USD_RATE

        # 2. Deduct 5% fee
        fee_usd = usd_value * WITHDRAWAL_FEE_PERCENT
        net_usd = usd_value - fee_usd

        # 3. Get GLAS price
        glas_price_wei = glas_contract.functions.glasPriceUsd().call()
        glas_price_usd = float(w3.from_wei(glas_price_wei, "ether"))
        if glas_price_usd <= 0:
            return jsonify({"error": "GLAS price not set"}), 500

        # Calculate GLAS amount
        glas_amount = net_usd / glas_price_usd

        # Two-bucket: only EARNED VW is withdrawable. Check BEFORE any on-chain op.
        if firestore_db:
            _wb = firestore_db.collection("tokenBalances").document(user_id).get()
            _pur, _earn = read_balances(_wb.to_dict() if _wb.exists else {})
            if _earn < stable_amount:
                return jsonify({"error": "Insufficient earned balance"}), 400

        # 4. Guardrail 1: daily cap
        already_withdrawn = get_daily_withdrawal_usd(user_id)
        if already_withdrawn + net_usd > DAILY_WITHDRAWAL_CAP_USD:
            remaining = max(0, DAILY_WITHDRAWAL_CAP_USD - already_withdrawn)
            return (
                jsonify(
                    {
                        "error": f"Daily withdrawal cap exceeded. Remaining today: ${remaining:.2f}",
                        "remainingUsd": remaining,
                    }
                ),
                400,
            )

        # 5. Guardrail 2: pool cap
        pool_balance_wei = glas_contract.functions.getPoolBalance().call()
        pool_balance = float(w3.from_wei(pool_balance_wei, "ether"))
        max_glas = pool_balance * POOL_DRAIN_CAP_PERCENT
        if glas_amount > max_glas:
            return (
                jsonify(
                    {
                        "error": f"Withdrawal exceeds pool drain cap ({POOL_DRAIN_CAP_PERCENT*100:.0f}% of pool). Max: {max_glas:.2f} GLAS",
                        "maxGlas": max_glas,
                    }
                ),
                400,
            )

        # 6. Sync stable token on-chain if needed
        stable_amount_wei = w3.to_wei(stable_amount, "ether")
        on_chain_balance_wei = token_contract.functions.getVirtualBalance(
            user_id_hash
        ).call()
        if on_chain_balance_wei < stable_amount_wei:
            deficit_wei = stable_amount_wei - on_chain_balance_wei
            print(
                f"Syncing {w3.from_wei(deficit_wei, 'ether')} stable tokens on-chain first."
            )
            sync_fn = token_contract.functions.mintToVirtual(
                user_id_hash, deficit_wei
            )
            send_contract_transaction(sync_fn, 200000)

        # 7. Burn stable tokens by exporting to burn address
        burn_fn = token_contract.functions.exportTokens(
            user_id_hash, stable_amount_wei, Web3.to_checksum_address(BURN_ADDRESS)
        )
        send_contract_transaction(burn_fn, 200000)

        # 8. Credit GLAS from pool to user virtual wallet
        glas_amount_wei = w3.to_wei(glas_amount, "ether")
        credit_fn = glas_contract.functions.creditFromPool(
            user_id_hash, glas_amount_wei
        )
        send_contract_transaction(credit_fn, 200000)

        # 9. (Optional) Export GLAS to real address
        export_tx_hash = None
        if recipient:
            export_fn = glas_contract.functions.exportTokens(
                user_id_hash, glas_amount_wei, recipient
            )
            export_hash, _ = send_contract_transaction(export_fn, 200000)
            export_tx_hash = export_hash.hex()

        # 10. Record withdrawal in Firestore
        record_withdrawal(user_id, net_usd, glas_amount, stable_amount)

        if firestore_db:
            balance_ref = firestore_db.collection("tokenBalances").document(user_id)

            @fb_firestore.transactional
            def _debit(txn):
                snap = balance_ref.get(transaction=txn)
                pur, earn = read_balances(snap.to_dict() if snap.exists else {})
                try:
                    _, new_earn = debit_earned(pur, earn, stable_amount)
                except InsufficientFunds:
                    return False
                txn.set(balance_ref, {
                    "purchasedBalance": pur,
                    "earnedBalance": new_earn,
                    "lastOnChainBalance": max(0, (snap.to_dict() or {}).get("lastOnChainBalance", 0) - stable_amount),
                }, merge=True)
                txn.set(firestore_db.collection("tokenTransactions").document(),
                        token_ledger_row(user_id, "earned", -stable_amount, "withdrawal"))
                return True

            debited_ok = _debit(firestore_db.transaction())
            if not debited_ok:
                print(f"[CRITICAL] withdraw reconciliation needed: user={user_id} stable={stable_amount} glas={glas_amount} — on-chain value moved but earnedBalance NOT debited (concurrent drain). Manual review required.", flush=True)

        response = {
            "success": True,
            "stableBurned": stable_amount,
            "feeDeducted": fee_usd,
            "usdValue": net_usd,
            "glasReceived": glas_amount,
            "glasPriceUsd": glas_price_usd,
        }
        if export_tx_hash:
            response["exportTransactionHash"] = export_tx_hash

        return jsonify(response)
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Withdraw tokens error: {e}")
        return jsonify({"error": f"Error withdrawing tokens: {e}"}), 500



def extract_virtual_burn_token_id(receipt, contract):
    """
    Extract the tokenId from the VirtualBurn event in the transaction receipt.
    """
    virtual_burn_event = contract.events.VirtualBurn()
    logs = virtual_burn_event.process_receipt(receipt)

    if logs:
        token_id = int(logs[0]["args"]["tokenId"])
        return token_id
    else:
        raise Exception("No VirtualBurn event found in receipt")


def pin_file_bytes_to_ipfs(file_bytes, filename="stitched.mp4", content_type="video/mp4"):
    """
    Upload raw file bytes (no base64) to IPFS via Filebase and return an
    ipfs:// URI. Used by the video-stitch flow.
    """
    ext = filename.rsplit(".", 1)[-1] if "." in filename else "bin"
    cid, _key = _filebase_put(f"nft/{uuid.uuid4().hex}.{ext}", file_bytes, content_type)
    return f"ipfs://{cid}"


@app.route("/burn", methods=["POST"])
def burn_nft():
    """
    POST endpoint to burn (delete) an NFT from a virtual wallet.
    Body: { userId, tokenId }
    """
    data = request.get_json()
    if not data or "userId" not in data or "tokenId" not in data:
        return jsonify({"error": "Missing userId or tokenId"}), 400

    user_id = data["userId"]
    err = _require_uid(user_id)
    if err:
        return err
    token_id = int(data["tokenId"])

    try:
        rate_limiting.check_token_tx_limit(firestore_db, fb_firestore, user_id, "burn")
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    try:
        user_id_hash = compute_user_id_hash(user_id)

        burn_fn = contract.functions.burnVirtual(user_id_hash, token_id)
        tx_hash, receipt = send_contract_transaction(burn_fn, 200000)

        return jsonify(
            {
                "success": True,
                "transaction_hash": tx_hash.hex(),
                "token_id": token_id,
                "receipt": make_json_serializable(receipt),
            }
        )
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Burn error: {e}")
        return jsonify({"error": f"Error burning token: {e}"}), 500


@app.route("/remint-post", methods=["POST"])
def remint_post():
    """
    POST endpoint to remint a post with a new privacy setting.
    Reuses the existing IPFS image URL (no re-upload needed).
    Body: { userId, tokenId, isPrivate, ipfsUrl, hqMediaUrl }

    Requires the post to exist and be owned by the caller
    (GAS_ABUSE_AUDIT-2026-11-25 finding #5: this route used to mint a new
    token for ANY tokenId with no existence/ownership check at all).
    """
    data = request.get_json()
    if not data or "userId" not in data or "tokenId" not in data:
        return jsonify({"error": "Missing required fields"}), 400

    user_id = data["userId"]
    err = _require_uid(user_id)
    if err:
        return err
    token_id = int(data["tokenId"])
    is_private = data.get("isPrivate", False)
    ipfs_url = data.get("ipfsUrl", "")
    hq_media_url = data.get("hqMediaUrl", "")

    # Public reminting still needs the media URL; private posts don't (their media is
    # not on public IPFS and the new metadata uses a placeholder), so allow empty ipfs.
    if not is_private and not ipfs_url:
        return jsonify({"error": "Missing ipfsUrl"}), 400

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    post_doc = firestore_db.collection("posts").document(str(token_id)).get()
    if not post_doc.exists:
        return jsonify({"error": "Post not found"}), 404
    if post_doc.to_dict().get("userId") != user_id:
        return jsonify({"error": "Forbidden: you do not own this post"}), 403

    try:
        rate_limiting.check_mint_limit(firestore_db, fb_firestore, user_id)
    except rate_limiting.RateLimitExceeded as e:
        return _rate_limit_response(e)

    try:
        # Create new ERC-721 metadata JSON and pin to IPFS. When switching to PRIVATE,
        # use a placeholder image so the public on-chain metadata never embeds the media.
        # NOTE (public -> private): if this post's media was already published to public
        # IPFS while it was public, that earlier copy may persist and cannot be guaranteed
        # removed; only the NEW token's metadata is placeholder-only.
        token_name = "AuthenSnap Photo"
        metadata_ipfs_url = pin_metadata_to_ipfs(
            PRIVATE_POST_PLACEHOLDER_IMAGE if is_private else ipfs_url, token_name
        )
        print(f"Remint metadata uploaded to IPFS: {metadata_ipfs_url}")

        # Mint new token on-chain
        user_id_hash = compute_user_id_hash(user_id)

        mint_fn = contract.functions.mintToVirtual(user_id_hash, metadata_ipfs_url)
        tx_hash, receipt = send_contract_transaction(mint_fn, 500000)
        new_token_id = extract_virtual_mint_token_id(receipt, contract)

        # Encrypt URLs if private
        returned_ipfs_url = ipfs_url
        returned_hq_url = hq_media_url
        if is_private:
            returned_ipfs_url = encrypt_url(ipfs_url)
            if hq_media_url:
                returned_hq_url = encrypt_url(hq_media_url)

        return jsonify(
            {
                "success": True,
                "token_id": new_token_id,
                "ipfs_uri": returned_ipfs_url,
                "metadata_uri": metadata_ipfs_url,
                "hqMediaUrl": returned_hq_url,
                "isPrivate": is_private,
                "transaction_hash": tx_hash.hex(),
            }
        )
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Remint error: {e}")
        return jsonify({"error": f"Error reminting post: {e}"}), 500


@app.route("/toggle-privacy", methods=["POST"])
def toggle_privacy():
    """
    POST endpoint to toggle privacy for all of a user's posts.
    Burns all existing tokens and remints them with the new privacy setting.
    Body: { userId, isPrivate }
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json()
    if not data or "userId" not in data or "isPrivate" not in data:
        return jsonify({"error": "Missing userId or isPrivate"}), 400

    user_id = data["userId"]
    is_private = data["isPrivate"]

    err = _require_uid(user_id)
    if err:
        return err

    try:
        # Read all user's posts from Firestore. Materialized to a list (not
        # streamed lazily) so the per-call post-count cap below can be
        # enforced BEFORE any burn/mint work starts.
        posts_ref = firestore_db.collection("posts")
        user_posts = list(posts_ref.where("userId", "==", user_id).stream())

        # Cap posts processed per call (GAS_ABUSE_AUDIT-2026-11-25 finding
        # #4: toggle-privacy was an unbounded 2-txs-per-post amplifier).
        # Rejecting outright (not silently truncating) so the client knows
        # to retry rather than believing every post was toggled.
        try:
            rate_limiting.enforce_toggle_max_posts(len(user_posts))
        except rate_limiting.RateLimitExceeded as e:
            return _rate_limit_response(e)

        # Daily-call + 1h-cooldown cap. Checked (and recorded) only once the
        # post-count is known to be processable, so a call rejected above for
        # having too many posts doesn't also burn one of the 2 daily slots.
        try:
            rate_limiting.check_toggle_rate_limit(firestore_db, fb_firestore, user_id)
        except rate_limiting.RateLimitExceeded as e:
            return _rate_limit_response(e)

        results = []
        for post_doc in user_posts:
            post_data = post_doc.to_dict()
            old_token_id = int(post_data.get("tokenId", 0))
            if old_token_id == 0:
                continue

            # Get the real (decrypted) ipfsUrl
            raw_ipfs_url = post_data.get("ipfsUrl", "")
            raw_hq_url = post_data.get("hqMediaUrl", "")

            # If currently private, decrypt URLs to get originals
            if post_data.get("isPrivate", False):
                try:
                    raw_ipfs_url = decrypt_url(raw_ipfs_url)
                except Exception:
                    pass  # Already unencrypted
                try:
                    if raw_hq_url:
                        raw_hq_url = decrypt_url(raw_hq_url)
                except Exception:
                    pass

            # 1. Burn old token on-chain
            user_id_hash = compute_user_id_hash(user_id)

            burn_fn = contract.functions.burnVirtual(user_id_hash, old_token_id)
            send_contract_transaction(burn_fn, 200000)

            # 2. Create new metadata JSON and pin to IPFS. When switching to PRIVATE, use
            # a placeholder image so the public on-chain metadata never embeds the media.
            # NOTE (transition limits): media that was already published to public IPFS
            # while the post was public may persist and cannot be guaranteed removed here;
            # and a post originally CREATED private has no public IPFS media, so toggling
            # it public leaves raw_ipfs_url empty (it stays viewable in-app via the GCS
            # copy, but is not (re)published to public IPFS by this path).
            token_name = "AuthenSnap Photo"
            media_type = post_data.get("mediaType", "photo")
            if media_type == "video":
                token_name = "AuthenSnap Video"
            metadata_ipfs_url = pin_metadata_to_ipfs(
                PRIVATE_POST_PLACEHOLDER_IMAGE if is_private else raw_ipfs_url,
                token_name,
                media_type=media_type,
            )

            # 3. Mint new token
            mint_fn = contract.functions.mintToVirtual(user_id_hash, metadata_ipfs_url)
            tx_hash, receipt = send_contract_transaction(mint_fn, 500000)
            new_token_id = extract_virtual_mint_token_id(receipt, contract)

            # 4. Encrypt URLs if switching to private
            returned_ipfs_url = raw_ipfs_url
            returned_hq_url = raw_hq_url
            if is_private:
                returned_ipfs_url = encrypt_url(raw_ipfs_url)
                if raw_hq_url:
                    returned_hq_url = encrypt_url(raw_hq_url)

            results.append(
                {
                    "oldTokenId": old_token_id,
                    "newTokenId": new_token_id,
                    "ipfsUri": returned_ipfs_url,
                    "hqMediaUrl": returned_hq_url,
                    "metadataUri": metadata_ipfs_url,
                    "mediaType": media_type,
                }
            )

        for r in results:
            old_id = str(r["oldTokenId"])
            new_id = str(r["newTokenId"])
            old_ref = firestore_db.collection("posts").document(old_id)
            old_snap = old_ref.get()
            if not old_snap.exists:
                continue
            old_data = old_snap.to_dict()
            new_ref = firestore_db.collection("posts").document(new_id)
            # copy likes + comments (top-level docs only, matching the client)
            for like in old_ref.collection("likes").stream():
                new_ref.collection("likes").document(like.id).set(like.to_dict())
            for c in old_ref.collection("comments").stream():
                new_ref.collection("comments").document(c.id).set(c.to_dict())
            new_ref.set(
                {
                    **old_data,
                    "tokenId": r["newTokenId"],
                    "ipfsUrl": r.get("ipfsUri"),
                    "hqMediaUrl": r.get("hqMediaUrl") or old_data.get("hqMediaUrl", ""),
                    "isPrivate": is_private,
                    "mediaType": r.get("mediaType") or old_data.get("mediaType", "photo"),
                }
            )
            for like in old_ref.collection("likes").stream():
                like.reference.delete()
            for c in old_ref.collection("comments").stream():
                c.reference.delete()
            old_ref.delete()

        return jsonify(
            {
                "success": True,
                "isPrivate": is_private,
                "results": results,
            }
        )
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Toggle privacy error: {e}")
        return jsonify({"error": f"Error toggling privacy: {e}"}), 500


def delete_doc_recursive(doc_ref):
    """
    Delete a Firestore document and ALL of its subcollections, depth-first.
    (Firestore never cascades subcollection deletes; the Admin SDK's
    doc_ref.collections() lets us enumerate them.)
    """
    for sub_collection in doc_ref.collections():
        for sub_doc in sub_collection.stream():
            delete_doc_recursive(sub_doc.reference)
    doc_ref.delete()


@app.route("/delete-account", methods=["POST"])
def delete_account():
    """
    Full account wipe. Auth via Firebase ID token; the uid comes from the
    token ONLY - any request body is ignored. Steps run in order, each
    best-effort: failures are appended to errors[] and later steps still run.
    Returns {"deleted": true, "errors": [...]}.
    """
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    errors = []
    user_id_hash = compute_user_id_hash(uid)
    user_ref = firestore_db.collection("users").document(uid)

    # -- Gather everything later steps need BEFORE deleting anything --
    username = None
    try:
        user_doc = user_ref.get()
        if user_doc.exists:
            username = (user_doc.to_dict() or {}).get("username")
    except Exception as e:
        errors.append(f"read users/{uid}: {e}")

    hq_token_ids = set()  # for hq_media/ GCS cleanup in step 3

    # 1. Burn all virtual-wallet NFTs (sequential; tx_lock serializes nonces
    #    against concurrent regular mints and background story mints).
    token_ids = []
    try:
        token_ids = [
            int(t) for t in contract.functions.getVirtualTokens(user_id_hash).call()
        ]
    except Exception as e:
        errors.append(f"getVirtualTokens: {e}")
    for token_id in token_ids:
        hq_token_ids.add(token_id)
        try:
            # Essential: account-deletion burns are the other user-facing,
            # essential on-chain path (alongside run_mint_pipeline) -- see
            # send_contract_transaction's docstring.
            burn_fn = contract.functions.burnVirtual(user_id_hash, token_id)
            send_contract_transaction(burn_fn, 200000, essential=True)
        except Exception as e:
            errors.append(f"burnVirtual {token_id}: {e}")

    # 2a. Own posts, including likes/comments (and any other) subcollections.
    own_post_ids = set()
    try:
        for post_doc in (
            firestore_db.collection("posts").where("userId", "==", uid).stream()
        ):
            own_post_ids.add(post_doc.id)
            try:
                hq_token_ids.add(int(post_doc.id))  # post doc id == tokenId
            except ValueError:
                pass
            try:
                delete_doc_recursive(post_doc.reference)
            except Exception as e:
                errors.append(f"delete post {post_doc.id}: {e}")
    except Exception as e:
        errors.append(f"query own posts: {e}")

    # 2b. Likes/comments this user left on OTHER posts (collection-group on
    #     the userId field both doc types carry); decrement parent counters
    #     best-effort, skipping posts we already deleted in 2a.
    for group_name, count_field in (("likes", "likesCount"), ("comments", "commentsCount")):
        try:
            group_query = firestore_db.collection_group(group_name).where(
                "userId", "==", uid
            )
            for item_doc in group_query.stream():
                post_ref = item_doc.reference.parent.parent
                try:
                    item_doc.reference.delete()
                    if post_ref is not None and post_ref.id not in own_post_ids:
                        post_ref.update({count_field: FirestoreIncrement(-1)})
                except Exception as e:
                    errors.append(f"delete {group_name} {item_doc.reference.path}: {e}")
        except Exception as e:
            errors.append(f"collection-group {group_name}: {e}")

    # 2b2. Reactions this user left on OTHER posts (collection-group on the
    #      userId field — postService.ts:363,376,389). Parent counter is a
    #      per-emoji MAP (posts/{id}.reactionCounts.{type} — postService.ts:54,
    #      371,394), NOT a single number, so we DO NOT decrement it here; we
    #      only delete the reaction doc. Reactions on the user's OWN posts are
    #      already gone via delete_doc_recursive in 2a.
    try:
        reactions_query = firestore_db.collection_group("reactions").where(
            "userId", "==", uid
        )
        for reaction_doc in reactions_query.stream():
            try:
                reaction_doc.reference.delete()
            except Exception as e:
                errors.append(f"delete reaction {reaction_doc.reference.path}: {e}")
    except Exception as e:
        errors.append(f"collection-group reactions: {e}")

    # 2c. Stories: GCS blob + views subcollection + doc (same treatment as
    #     /cleanup-expired-stories, line ~1688).
    try:
        for story_doc in (
            firestore_db.collection("stories").where("userId", "==", uid).stream()
        ):
            story_data = story_doc.to_dict() or {}
            blob_path = story_data.get("mediaPath", "").replace("/media/", "", 1)
            try:
                if gcs_bucket and blob_path:
                    blob = gcs_bucket.blob(blob_path)
                    if blob.exists():
                        blob.delete()
                delete_doc_recursive(story_doc.reference)
            except Exception as e:
                errors.append(f"delete story {story_doc.id}: {e}")
    except Exception as e:
        errors.append(f"query stories: {e}")

    # 2d. Follow/block mirror docs on OTHER users. Must run before 2i wipes
    #     our own subcollections (the doc ids ARE the other users' uids -
    #     postService.ts:768-779, blockService.ts:26-27). blocked/blockedBy
    #     may not exist yet (built by the block-users section); streaming an
    #     absent subcollection just yields nothing.
    mirror_map = (
        ("followers", "following"),   # users/{F}/following/{uid}
        ("following", "followers"),   # users/{T}/followers/{uid}
        ("blocked", "blockedBy"),     # users/{T}/blockedBy/{uid}
        ("blockedBy", "blocked"),     # users/{B}/blocked/{uid}
    )
    for own_sub, mirror_sub in mirror_map:
        try:
            for edge_doc in user_ref.collection(own_sub).stream():
                try:
                    (
                        firestore_db.collection("users")
                        .document(edge_doc.id)
                        .collection(mirror_sub)
                        .document(uid)
                        .delete()
                    )
                except Exception as e:
                    errors.append(f"mirror {mirror_sub} on {edge_doc.id}: {e}")
        except Exception as e:
            errors.append(f"list {own_sub}: {e}")

    # 2e. Username reservation (usernames/{name}, profileService.ts:37).
    if username:
        try:
            firestore_db.collection("usernames").document(username).delete()
        except Exception as e:
            errors.append(f"delete usernames/{username}: {e}")

    # 2f. Token balance doc (tokenBalances/{uid} — tokenService.ts, server.py:3429).
    try:
        firestore_db.collection("tokenBalances").document(uid).delete()
    except Exception as e:
        errors.append(f"delete tokenBalances/{uid}: {e}")

    # 2g. DM threads containing the user, incl. messages subcollections
    #     (dmThreads.participantIds — dmService.ts:167).
    try:
        dm_query = firestore_db.collection("dmThreads").where(
            "participantIds", "array_contains", uid
        )
        for thread_doc in dm_query.stream():
            try:
                delete_doc_recursive(thread_doc.reference)
            except Exception as e:
                errors.append(f"delete dmThread {thread_doc.id}: {e}")
    except Exception as e:
        errors.append(f"query dmThreads: {e}")

    # 2h. Notifications the user SENT (actorId field, collection-group —
    #     notificationService.ts:60,70). Notifications TO the user live at
    #     users/{uid}/notifications and are removed with the user doc in 2i.
    try:
        notif_query = firestore_db.collection_group("notifications").where(
            "actorId", "==", uid
        )
        for notif_doc in notif_query.stream():
            try:
                notif_doc.reference.delete()
            except Exception as e:
                errors.append(f"delete notification {notif_doc.reference.path}: {e}")
    except Exception as e:
        errors.append(f"collection-group notifications: {e}")

    # 2i. Collected-shelf docs (top-level "collections", field collectorId —
    #     postService.ts:493-494). One doc per post the user collected.
    try:
        collections_query = firestore_db.collection("collections").where(
            "collectorId", "==", uid
        )
        for coll_doc in collections_query.stream():
            try:
                coll_doc.reference.delete()
            except Exception as e:
                errors.append(f"delete collection {coll_doc.id}: {e}")
    except Exception as e:
        errors.append(f"query collections: {e}")

    # 2j. Circle memberships (top-level "circleMembers", field userId, doc id
    #     "{slug}_{uid}", each carries a slug — postService.ts:533,539,582-583).
    #     Best-effort decrement the owning circles/{slug}.memberCount, which IS
    #     a simple numeric field (postService.ts:65,543,560).
    try:
        members_query = firestore_db.collection("circleMembers").where(
            "userId", "==", uid
        )
        for member_doc in members_query.stream():
            slug = (member_doc.to_dict() or {}).get("slug")
            try:
                member_doc.reference.delete()
                if slug:
                    firestore_db.collection("circles").document(slug).update(
                        {"memberCount": FirestoreIncrement(-1)}
                    )
            except Exception as e:
                errors.append(f"delete circleMember {member_doc.id}: {e}")
    except Exception as e:
        errors.append(f"query circleMembers: {e}")

    # 2k. Finally the user doc + ALL its subcollections (following, followers,
    #     blocked, blockedBy, notifications, studioItems, ...).
    try:
        delete_doc_recursive(user_ref)
    except Exception as e:
        errors.append(f"delete users/{uid}: {e}")

    # 3. GCS cleanup: story blobs (stories/{uid}/, server.py:1710), studio
    #    blobs incl. thumbnails (studio/{uid}/, server.py:1808/1821), and
    #    hq_media/{tokenId}[.jpg|.mp4|_thumb.jpg] (server.py:796, 1285, 1310).
    if gcs_bucket:
        for prefix in (f"stories/{uid}/", f"studio/{uid}/"):
            try:
                for blob in gcs_bucket.list_blobs(prefix=prefix):
                    blob.delete()
            except Exception as e:
                errors.append(f"gcs prefix {prefix}: {e}")
        for token_id in hq_token_ids:
            for name in (
                f"hq_media/{token_id}.jpg",
                f"hq_media/{token_id}.mp4",
                f"hq_media/{token_id}_thumb.jpg",
            ):
                try:
                    blob = gcs_bucket.blob(name)
                    if blob.exists():
                        blob.delete()
                except Exception as e:
                    errors.append(f"gcs {name}: {e}")
    else:
        errors.append("gcs not configured, skipped blob cleanup")

    # 4. Firebase Auth account (Admin SDK).
    try:
        firebase_auth.delete_user(uid)
    except Exception as e:
        errors.append(f"auth delete_user: {e}")

    print(f"Account {uid} deleted with {len(errors)} errors")
    return jsonify({"deleted": True, "errors": errors})


def resolve_stitch_params(data):
    """Parse stitch params from a JSON (GCS-reference) request body."""
    clip_count = int(data.get("clipCount", 0))
    if clip_count < 2:
        raise ValueError("At least 2 video clips are required")
    collect_price_raw = data.get("collectPrice", "")
    try:
        collect_price = float(collect_price_raw) if collect_price_raw not in ("", None) else None
    except (ValueError, TypeError):
        collect_price = None
    # Overlay params get interpolated into an FFmpeg filtergraph, so when an
    # overlay is requested they are whitelisted (not escaped): fontsize must be
    # a small integer, color a named color or hex value. Without an overlay the
    # params are unused — force defaults so junk values can't fail the request.
    text_overlay = (data.get("textOverlay") or "").strip()
    text_font_size = str(data.get("textFontSize", "48"))
    text_color = str(data.get("textColor", "white"))
    if text_overlay:
        if not re.fullmatch(r"\d{1,3}", text_font_size) or not 8 <= int(text_font_size) <= 300:
            raise ValueError("Invalid textFontSize")
        if not re.fullmatch(r"[A-Za-z]{1,30}|(0x|#)?[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", text_color):
            raise ValueError("Invalid textColor")
    else:
        text_font_size, text_color = "48", "white"
    return {
        "stitch_id": data["stitchId"],
        "clip_count": clip_count,
        "user_id": data.get("userId"),
        "should_mint": str(data.get("mint", "true")).lower() == "true",
        "text_overlay": text_overlay,
        "text_font_size": text_font_size,
        "text_color": text_color,
        "is_private": bool(data.get("isPrivate", False)),
        "caption": (data.get("caption") or "").strip() or None,
        "circle_slug": (data.get("circleSlug") or "").strip() or None,
        "collect_enabled": str(data.get("collectEnabled", "true")).lower() != "false",
        "collect_price": collect_price,
    }


@app.route("/stitch", methods=["POST"])
def stitch_videos():
    """
    POST endpoint that accepts a JSON body referencing clips already uploaded to GCS:
      - stitchId: id used to locate uploaded clips at stitch_uploads/{stitchId}/{i}.mp4
      - clipCount: number of clips (>= 2)
      - userId: Firebase user ID
      - mint: "true" or "false" (optional, default "true")
      - textOverlay: optional text to burn into the video (static, full duration)
      - textFontSize: optional font size for overlay (default 48)
      - textColor: optional color for overlay (default "white")

    Stitches videos with FFmpeg concat, optionally mints the result as an NFT.
    """
    data = request.get_json(silent=True) or {}
    try:
        params = resolve_stitch_params(data)
    except (ValueError, KeyError) as e:
        return jsonify({"error": str(e) or "Invalid stitch request"}), 400

    user_id = params["user_id"]
    should_mint = params["should_mint"]
    text_overlay = params["text_overlay"]
    text_font_size = params["text_font_size"]
    text_color = params["text_color"]
    is_private = params["is_private"]
    caption = params["caption"]
    circle_slug = params["circle_slug"]
    collect_enabled = params["collect_enabled"]
    collect_price = params["collect_price"]

    if should_mint and not user_id:
        return jsonify({"error": "userId is required when minting"}), 400
    # Auth unconditionally (not just when minting): stitching burns ffmpeg CPU
    # and GCS bandwidth, so anonymous callers shouldn't reach it at all.
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if user_id and uid != user_id:
        # 401 (not 403) to preserve this route's original mismatch response —
        # pinned by test_stitch_inputs.py and shipped-client error handling.
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not gcs_bucket:
        return jsonify({"error": "Storage not configured"}), 500

    # Combined mint-action counter -- only when this call will actually mint
    # (mint=false just returns the stitched file, no on-chain cost), and
    # before the ffmpeg download/encode work below.
    if should_mint:
        try:
            rate_limiting.check_mint_limit(firestore_db, fb_firestore, user_id)
        except rate_limiting.RateLimitExceeded as e:
            return _rate_limit_response(e)

    tmp_dir = tempfile.mkdtemp()
    try:
        # Download clips from GCS (uploaded by the client via /mint/upload-url
        # with objectKind "stitch") into the temp directory.
        input_paths = []
        for i in range(params["clip_count"]):
            blob = gcs_bucket.blob(stitch_object_path(params["stitch_id"], i))
            if not blob.exists():
                return jsonify({"error": f"Clip {i} not found"}), 400
            path = os.path.join(tmp_dir, f"clip_{i}.mp4")
            blob.download_to_filename(path)
            input_paths.append(path)

        # Write FFmpeg concat list
        list_path = os.path.join(tmp_dir, "list.txt")
        with open(list_path, "w") as lf:
            for p in input_paths:
                lf.write(f"file '{p}'\n")

        output_path = os.path.join(tmp_dir, "output.mp4")

        # Run FFmpeg concat
        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                list_path,
                "-c",
                "copy",
                output_path,
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            print(f"FFmpeg stderr: {result.stderr}")
            return jsonify({"error": f"FFmpeg failed: {result.stderr[-500:]}"}), 500

        # Apply text overlay if provided
        if text_overlay:
            overlay_input = output_path
            output_path = os.path.join(tmp_dir, "output_text.mp4")
            # The text goes through a textfile (never inline in the filtergraph)
            # so no user-controlled characters reach the filter parser; fontsize
            # and fontcolor were whitelisted in resolve_stitch_params.
            overlay_text_path = os.path.join(tmp_dir, "overlay.txt")
            with open(overlay_text_path, "w", encoding="utf-8") as tf:
                tf.write(text_overlay)
            drawtext_filter = (
                f"drawtext=textfile='{overlay_text_path}'"
                f":fontsize={text_font_size}"
                f":fontcolor={text_color}"
                f":x=(w-text_w)/2:y=(h-text_h)/2"
                f":borderw=2:bordercolor=black@0.6"
            )
            text_result = subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-i", overlay_input,
                    "-vf", drawtext_filter,
                    "-codec:a", "copy",
                    output_path,
                ],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if text_result.returncode != 0:
                print(f"FFmpeg text overlay stderr: {text_result.stderr}")
                return jsonify({"error": f"Text overlay failed: {text_result.stderr[-500:]}"}), 500

        with open(output_path, "rb") as of:
            stitched_bytes = of.read()

        if not should_mint:
            # Return stitched video as file download
            from flask import send_file
            import io

            return send_file(
                io.BytesIO(stitched_bytes),
                mimetype="video/mp4",
                as_attachment=True,
                download_name="stitched.mp4",
            )

        # CSAM screen BEFORE compression/IPFS pin/mint -- only reachable when
        # should_mint, since the non-minting branch above never pins/publishes.
        # No tokenId exists yet, so a "pending" ticket is patched with it
        # below once minting succeeds (mirrors run_mint_pipeline).
        guard, csam_ticket_id = _csam_screen_or_reject(
            stitched_bytes, "video/mp4",
            {"uid": user_id, "source": "stitch", "stitchId": params["stitch_id"]},
            "Upload could not be processed.",
        )
        if guard is not None:
            return guard

        # Compress stitched video: 720p for IPFS, 1080p for Firebase Storage
        try:
            lq_bytes = compress_video(
                stitched_bytes, target_height=720, max_fps=30, strip_metadata=True
            )
            hq_bytes = compress_video(stitched_bytes, target_height=1080, max_fps=60)
        except Exception as e:
            print(f"Stitch compression failed, using original: {e}")
            lq_bytes = stitched_bytes
            hq_bytes = stitched_bytes

        # Mint flow: pin 720p to IPFS → create metadata → mint on-chain
        video_ipfs_url = pin_file_bytes_to_ipfs(lq_bytes, "stitched.mp4")
        print(f"Stitched video (720p) uploaded to IPFS: {video_ipfs_url}")

        metadata_ipfs_url = pin_metadata_to_ipfs(
            video_ipfs_url, "AuthenSnap Video", media_type="video"
        )
        print(f"Metadata uploaded to IPFS: {metadata_ipfs_url}")

        # Mint on-chain
        user_id_hash = compute_user_id_hash(user_id)

        mint_fn = contract.functions.mintToVirtual(user_id_hash, metadata_ipfs_url)
        tx_hash, receipt = send_contract_transaction(mint_fn, 500000)
        token_id = extract_virtual_mint_token_id(receipt, contract)

        # Any CSAM screening ticket written above had no tokenId yet; attach
        # it now so /csam/sweep can locate (and if needed take down) this
        # exact post, same as run_mint_pipeline does post-mint.
        if csam_ticket_id:
            csam_screening.attach_ticket_linkage(firestore_db, csam_ticket_id, tokenId=str(token_id))

        # Upload 1080p HQ version to Firebase Storage
        hq_media_url = upload_to_firebase_storage(
            hq_bytes, f"{token_id}.mp4", "video/mp4"
        )
        if hq_media_url:
            print(
                f"HQ stitched video (1080p) uploaded to Firebase Storage: {hq_media_url}"
            )

        response_data = {
            "transaction_hash": tx_hash.hex(),
            "token_id": token_id,
            "ipfs_uri": video_ipfs_url,
            "metadata_uri": metadata_ipfs_url,
            "mediaType": "video",
            "user_id": user_id,
            "receipt": make_json_serializable(receipt),
        }

        if hq_media_url:
            response_data["hqMediaUrl"] = hq_media_url

        # Server is the sole writer of the post doc (the client no longer calls
        # savePost), so rankScore / moderation / userId can't be forged client-side.
        save_post_server(
            token_id,
            response_data,
            user_id,
            is_private,
            caption,
            circle_slug,
            collect_enabled,
            collect_price,
        )

        return jsonify(response_data)

    except subprocess.TimeoutExpired:
        return jsonify({"error": "FFmpeg processing timed out"}), 500
    except rate_limiting.CircuitBreakerTripped as e:
        return _circuit_breaker_response(e)
    except Exception as e:
        print(f"Stitch error: {e}")
        return jsonify({"error": f"Error stitching videos: {e}"}), 500
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        for i in range(params["clip_count"]):
            try:
                gcs_bucket.blob(stitch_object_path(params["stitch_id"], i)).delete()
            except Exception:
                pass


@app.route("/posts/<token_id>/sync-counts", methods=["POST"])
def sync_post_counts(token_id):
    """Recompute a post's social counters (likesCount, reactionCounts, commentsCount)
    from the per-user leaf docs / comments and write them authoritatively. These
    counters are NOT client-writable (Firestore rules), so this is the only path that
    maintains them: a client can add/remove only its OWN like/reaction/comment doc, and
    the true count is derived here — closing the counter-forgery hole (audit #1)."""
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Unauthorized"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    post_ref = firestore_db.collection("posts").document(str(token_id))
    if not post_ref.get().exists:
        return jsonify({"error": "Post not found"}), 404

    # Derived from the leaf subcollections. O(n) reads — fine at current scale;
    # switch to .count() aggregation queries if a post's likes/comments grow large.
    # commentsCount counts every comment doc, including replies and soft-deleted
    # tombstones (matches the old client semantics: soft-delete does not decrement).
    likes_count = sum(1 for _ in post_ref.collection("likes").stream())
    comments_count = sum(1 for _ in post_ref.collection("comments").stream())
    reaction_counts = {}
    for r in post_ref.collection("reactions").stream():
        t = (r.to_dict() or {}).get("type")
        if t:
            reaction_counts[t] = reaction_counts.get(t, 0) + 1

    post_ref.set(
        {
            "likesCount": likes_count,
            "commentsCount": comments_count,
            "reactionCounts": reaction_counts,
        },
        merge=True,
    )
    return jsonify(
        {
            "likesCount": likes_count,
            "commentsCount": comments_count,
            "reactionCounts": reaction_counts,
        }
    )


# ============================================================
# Explore Feed Endpoints
# ============================================================


@app.route("/explore", methods=["GET"])
def explore_feed():
    """
    GET endpoint for ranked explore feed.
    Query params: limit (default 8), cursor (base64-encoded tokenId for pagination)
    Returns { posts: [...], nextCursor: string|null }
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    limit = request.args.get("limit", 8, type=int)
    cursor = request.args.get("cursor", None)

    try:
        posts_ref = firestore_db.collection("posts")
        q = (
            posts_ref.where("flagged", "==", False)
            .where("isPrivate", "==", False)
            .order_by("rankScore", direction="DESCENDING")
            .limit(limit + 1)
        )

        # Apply cursor-based pagination
        if cursor:
            try:
                cursor_token_id = base64.b64decode(cursor).decode("utf-8")
                cursor_doc = (
                    firestore_db.collection("posts").document(cursor_token_id).get()
                )
                if cursor_doc.exists:
                    q = q.start_after(cursor_doc)
            except Exception as e:
                print(f"Invalid cursor: {e}")

        docs = list(q.stream())

        # Determine if there's a next page
        has_next = len(docs) > limit
        if has_next:
            docs = docs[:limit]

        # Lazy refresh: recompute scores and batch-write if changed
        import time

        now = time.time()
        batch = firestore_db.batch()
        batch_count = 0
        posts_result = []

        for doc_snap in docs:
            data = doc_snap.to_dict()

            # Recompute score
            created_at = data.get("createdAt")
            if created_at:
                created_at_seconds = created_at.timestamp()
            else:
                created_at_seconds = now

            new_score = compute_rank_score(
                data.get("likesCount", 0),
                data.get("commentsCount", 0),
                created_at_seconds,
            )

            old_score = data.get("rankScore", 0)
            if abs(new_score - old_score) > 0.001:
                batch.update(doc_snap.reference, {"rankScore": new_score})
                batch_count += 1
                data["rankScore"] = new_score

            # Serialize post for response
            post_out = {}
            for k, v in data.items():
                if hasattr(v, "timestamp"):
                    post_out[k] = int(v.timestamp() * 1000)  # millis for JS
                else:
                    post_out[k] = v
            posts_result.append(post_out)

        if batch_count > 0:
            batch.commit()
            print(f"Lazy refresh: updated {batch_count} scores")

        # Build next cursor
        next_cursor = None
        if has_next and docs:
            last_token_id = str(docs[-1].to_dict().get("tokenId", docs[-1].id))
            next_cursor = base64.b64encode(last_token_id.encode("utf-8")).decode(
                "utf-8"
            )

        return jsonify({"posts": posts_result, "nextCursor": next_cursor})

    except Exception as e:
        print(f"Explore feed error: {e}")
        return jsonify({"error": f"Error fetching explore feed: {e}"}), 500


@app.route("/related/<token_id>", methods=["GET"])
def related_feed(token_id):
    """
    GET endpoint for a post's "related" feed.

    Ordering (all public, non-flagged posts, by descending rankScore within
    each group):
      1. the anchor post itself (so the client always renders it at the top)
      2. posts sharing >=1 AI tag with the anchor  (topical match)
      3. everything else                            (algo-score fallback)

    Matched + fallback posts are drawn from the top-`RELATED_POOL_SIZE` ranked
    posts, then offset-paginated. The anchor is fetched by id directly, so it is
    included even if private/flagged (the user already opened it).

    Query params: limit (default 8), cursor (base64-encoded integer offset)
    Returns { posts: [...], nextCursor: string|null }
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    limit = request.args.get("limit", 8, type=int)
    cursor = request.args.get("cursor", None)

    # Cursor is a base64-encoded offset into the ordered result list.
    offset = 0
    if cursor:
        try:
            offset = max(0, int(base64.b64decode(cursor).decode("utf-8")))
        except Exception as e:
            print(f"Invalid related cursor: {e}")
            offset = 0

    try:
        # Anchor post (fetched by id, independent of the public filter).
        anchor_snap = firestore_db.collection("posts").document(str(token_id)).get()
        anchor = anchor_snap.to_dict() if anchor_snap.exists else None
        anchor_tags = set(anchor.get("tags", []) or []) if anchor else set()

        # Candidate pool: top-ranked public, non-flagged posts. Reuses the same
        # composite index as /explore (no new index required).
        pool_docs = list(
            firestore_db.collection("posts")
            .where("flagged", "==", False)
            .where("isPrivate", "==", False)
            .order_by("rankScore", direction="DESCENDING")
            .limit(RELATED_POOL_SIZE)
            .stream()
        )

        # Partition the pool into tag-matches and the rest, each preserving the
        # rankScore order from the stream.
        matched = []
        others = []
        for doc_snap in pool_docs:
            if doc_snap.id == str(token_id):
                continue  # anchor is prepended separately
            data = doc_snap.to_dict()
            post_tags = set(data.get("tags", []) or [])
            if anchor_tags and (post_tags & anchor_tags):
                matched.append(data)
            else:
                others.append(data)

        ordered = matched + others
        full = ([anchor] + ordered) if anchor is not None else ordered

        page = full[offset : offset + limit]
        has_next = len(full) > offset + limit

        posts_result = []
        for data in page:
            post_out = {}
            for k, v in data.items():
                if hasattr(v, "timestamp"):
                    post_out[k] = int(v.timestamp() * 1000)  # millis for JS
                else:
                    post_out[k] = v
            posts_result.append(post_out)

        next_cursor = None
        if has_next:
            next_offset = offset + limit
            next_cursor = base64.b64encode(
                str(next_offset).encode("utf-8")
            ).decode("utf-8")

        return jsonify({"posts": posts_result, "nextCursor": next_cursor})

    except Exception as e:
        print(f"Related feed error: {e}")
        return jsonify({"error": f"Error fetching related feed: {e}"}), 500


@app.route("/refresh-scores", methods=["POST"])
def refresh_scores():
    """
    POST endpoint to recompute rankScore for all posts from the last 7 days.
    Also backfills missing isPrivate and rankScore fields on older posts.
    """
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    try:
        import time
        from datetime import datetime, timedelta

        now = time.time()
        cutoff = datetime.utcnow() - timedelta(days=7)

        posts_ref = firestore_db.collection("posts")
        updated_count = 0

        # Process recent posts (last 7 days)
        recent_query = posts_ref.where("createdAt", ">=", cutoff).stream()
        batch = firestore_db.batch()
        batch_size = 0

        for doc_snap in recent_query:
            data = doc_snap.to_dict()
            created_at = data.get("createdAt")
            if created_at:
                created_at_seconds = created_at.timestamp()
            else:
                created_at_seconds = now

            new_score = compute_rank_score(
                data.get("likesCount", 0),
                data.get("commentsCount", 0),
                created_at_seconds,
            )

            update_data = {"rankScore": new_score}

            # Backfill isPrivate if missing
            if "isPrivate" not in data:
                update_data["isPrivate"] = False

            batch.update(doc_snap.reference, update_data)
            batch_size += 1
            updated_count += 1

            # Firestore batch limit is 500
            if batch_size >= 500:
                batch.commit()
                batch = firestore_db.batch()
                batch_size = 0

        # Also backfill older posts that are missing rankScore or isPrivate
        all_docs = posts_ref.stream()
        for doc_snap in all_docs:
            data = doc_snap.to_dict()
            needs_update = False
            update_data = {}

            if "rankScore" not in data:
                created_at = data.get("createdAt")
                if created_at:
                    created_at_seconds = created_at.timestamp()
                else:
                    created_at_seconds = now
                update_data["rankScore"] = compute_rank_score(
                    data.get("likesCount", 0),
                    data.get("commentsCount", 0),
                    created_at_seconds,
                )
                needs_update = True

            if "isPrivate" not in data:
                update_data["isPrivate"] = False
                needs_update = True

            if needs_update:
                batch.update(doc_snap.reference, update_data)
                batch_size += 1
                updated_count += 1

                if batch_size >= 500:
                    batch.commit()
                    batch = firestore_db.batch()
                    batch_size = 0

        if batch_size > 0:
            batch.commit()

        print(f"Refresh scores: updated {updated_count} posts")
        return jsonify({"postsUpdated": updated_count})

    except Exception as e:

        print(f"Refresh scores error: {e}")
        return jsonify({"error": f"Error refreshing scores: {e}"}), 500


# ============================================================
# Stripe Token Purchase Endpoints
# ============================================================


@app.route("/create-checkout-session", methods=["POST"])
def create_checkout_session():
    """
    POST endpoint to create a Stripe Checkout Session for token purchases.
    Requires Firebase ID token in Authorization header.
    Body: { tokens, successUrl, cancelUrl }
    """
    if not stripe.api_key:
        return jsonify({"error": "Stripe not configured"}), 500

    # 1. Verify Firebase ID token
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401

    data = request.get_json()
    if not data or "tokens" not in data:
        return jsonify({"error": "Missing tokens in request body"}), 400

    tokens = data["tokens"]
    success_url = data.get("successUrl")
    cancel_url = data.get("cancelUrl")

    if not success_url or not cancel_url:
        return jsonify({"error": "Missing successUrl or cancelUrl"}), 400

    # 2. Validate token amount (1,000–1,000,000, multiples of 1,000)
    if (
        not isinstance(tokens, int)
        or tokens < 1000
        or tokens > 1000000
        or tokens % 1000 != 0
    ):
        return jsonify(
            {"error": "Invalid token amount. Must be between 1,000 and 1,000,000, in multiples of 1,000."}
        ), 400

    # 3. Calculate price: tokens / 1000 * 100 cents
    amount_cents = (tokens // 1000) * 100

    # 4. Create Stripe Checkout Session
    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=[
                {
                    "price_data": {
                        "currency": "usd",
                        "product_data": {
                            "name": f"{tokens:,} Glas Tokens",
                        },
                        "unit_amount": amount_cents,
                    },
                    "quantity": 1,
                }
            ],
            metadata={
                "userId": uid,
                "tokens": str(tokens),
            },
            success_url=success_url,
            cancel_url=cancel_url,
        )

        return jsonify({"url": session.url})
    except Exception as e:
        print(f"Stripe checkout error: {e}")
        return jsonify({"error": "Failed to create checkout session"}), 500


@app.route("/verify-payment", methods=["POST"])
def verify_payment():
    """
    POST endpoint to verify a Stripe payment and credit tokens.
    Body: { sessionId }
    """
    if not stripe.api_key:
        return jsonify({"error": "Stripe not configured"}), 500
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json()
    if not data or "sessionId" not in data:
        return jsonify({"error": "Missing sessionId"}), 400

    session_id = data["sessionId"]
    if not isinstance(session_id, str) or not session_id:
        return jsonify({"error": "Invalid sessionId"}), 400

    try:
        # 1. Idempotency check
        completed_ref = firestore_db.collection("completedPurchases").document(session_id)
        completed_doc = completed_ref.get()

        if completed_doc.exists:
            doc_data = completed_doc.to_dict()
            return jsonify({
                "success": True,
                "tokens": doc_data.get("tokens", 0),
                "alreadyProcessed": True,
            })

        # 2. Retrieve Stripe session
        session = stripe.checkout.Session.retrieve(session_id)

        if session.payment_status != "paid":
            return jsonify({"error": "Payment not completed"}), 400

        # 3. Read metadata (use bracket access for stripe SDK compatibility)
        try:
            user_id = session["metadata"]["userId"]
            tokens = int(session["metadata"]["tokens"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Invalid session metadata"}), 400

        if not user_id or not tokens:
            return jsonify({"error": "Invalid session metadata"}), 400

        # 4. Atomic Firestore batch write
        batch = firestore_db.batch()

        balance_ref = firestore_db.collection("tokenBalances").document(user_id)
        batch.set(
            balance_ref,
            {"purchasedBalance": FirestoreIncrement(tokens)},
            merge=True,
        )
        batch.set(
            firestore_db.collection("tokenTransactions").document(),
            token_ledger_row(user_id, "purchased", tokens, "purchase"),
        )

        batch.set(completed_ref, {
            "userId": user_id,
            "tokens": tokens,
            "processedAt": SERVER_TIMESTAMP,
            "stripeSessionId": session_id,
        })

        batch.commit()

        return jsonify({"success": True, "tokens": tokens})
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"Verify payment error: {e}", flush=True)
        return jsonify({"error": f"Failed to verify payment: {e}"}), 500


def _sync_creator_balance_async(creator_id, creator_balance, creator_last_on_chain):
    """Best-effort background on-chain reconcile once creator earnings cross the
    threshold (mirrors the client's old non-blocking post-commit sync)."""
    def run():
        try:
            delta = creator_balance - creator_last_on_chain
            if delta < SYNC_THRESHOLD or not token_contract:
                return
            creator_hash = compute_user_id_hash(creator_id)
            # Same amount->wei conversion and mintToVirtual call as /sync-token-balance:
            amount_wei = w3.to_wei(delta, "ether")
            send_contract_transaction(
                token_contract.functions.mintToVirtual(creator_hash, amount_wei), 300000
            )
            firestore_db.collection("tokenBalances").document(creator_id).set(
                {"lastOnChainBalance": creator_balance}, merge=True
            )
        except Exception as e:
            print(f"[economy sync] non-fatal for {creator_id}: {e}")
    threading.Thread(target=run, daemon=True).start()


@app.route("/collect-post", methods=["POST"])
def collect_post():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    token_id = data.get("tokenId")
    collector_id = data.get("collectorId")
    creator_id = data.get("creatorId")
    if token_id is None or not collector_id or not creator_id:
        return jsonify({"error": "tokenId, collectorId, creatorId are required"}), 400
    if uid != collector_id:
        return jsonify({"error": "Forbidden: caller must be the collector"}), 403

    token_id_str = str(token_id)
    collection_ref = firestore_db.collection("collections").document(f"{token_id_str}_{collector_id}")
    post_ref = firestore_db.collection("posts").document(token_id_str)
    collector_ref = firestore_db.collection("tokenBalances").document(collector_id)
    creator_ref = firestore_db.collection("tokenBalances").document(creator_id)
    platform_ref = firestore_db.collection("tokenBalances").document("PLATFORM")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    @fb_firestore.transactional
    def run(txn):
        if collection_ref.get(transaction=txn).exists:
            return {"status": "dup"}
        post_snap = post_ref.get(transaction=txn)
        post_data = post_snap.to_dict() if post_snap.exists else {}
        if post_data.get("collectEnabled") is False:
            return {"status": "disabled"}
        raw_price = post_data.get("collectPrice")
        price = raw_price if isinstance(raw_price, (int, float)) else DEFAULT_COLLECT_PRICE
        p, creator_earns, platform_cut = collect_split(price)

        collector_snap = collector_ref.get(transaction=txn)
        col_pur, col_earn = read_balances(collector_snap.to_dict() if collector_snap.exists else {})
        try:
            new_col_pur, _ = spend_purchased(col_pur, col_earn, p)
        except InsufficientFunds:
            return {"status": "insufficient"}

        creator_snap = creator_ref.get(transaction=txn)
        creator_data = creator_snap.to_dict() if creator_snap.exists else {}
        cre_pur, cre_earn = read_balances(creator_data)
        _, new_cre_earn = credit_earned(cre_pur, cre_earn, creator_earns)
        creator_last_on_chain = creator_data.get("lastOnChainBalance", 0)

        platform_snap = platform_ref.get(transaction=txn)
        platform_balance = (platform_snap.to_dict() or {}).get("balance", 0) if platform_snap.exists else 0

        # Collector: debit Purchased only (earned untouched).
        txn.set(collector_ref, {"purchasedBalance": new_col_pur}, merge=True)
        # Creator: credit Earned only; keep on-chain bookkeeping (now tracks earned).
        # Also persist purchasedBalance so a legacy/un-migrated creator doc self-migrates
        # here instead of being left with an implicit-fallback purchased bucket.
        txn.set(creator_ref, {"purchasedBalance": cre_pur, "earnedBalance": new_cre_earn, "lastOnChainBalance": creator_last_on_chain}, merge=True)
        # Platform cut: unchanged (server revenue, not a user bucket).
        txn.set(platform_ref, {"balance": platform_balance + platform_cut}, merge=True)

        txn.set(collection_ref, {"tokenId": token_id, "collectorId": collector_id, "creatorId": creator_id, "createdAt": now_ms})
        txn.set(post_ref, {"collectsCount": FirestoreIncrement(1)}, merge=True)
        txn.set(firestore_db.collection("tokenTransactions").document(),
                token_ledger_row(collector_id, "purchased", -p, "collect_spend", related_user_id=creator_id, token_id=token_id_str))
        txn.set(firestore_db.collection("tokenTransactions").document(),
                token_ledger_row(creator_id, "earned", creator_earns, "collect_earning", related_user_id=collector_id, token_id=token_id_str))
        return {"status": "ok", "creatorEarned": new_cre_earn, "creatorLastOnChain": creator_last_on_chain}

    result = run(firestore_db.transaction())
    status = result["status"]
    if status == "dup":
        return jsonify({"collected": False})
    if status == "disabled":
        return jsonify({"error": "Collecting is turned off for this post"}), 400
    if status == "insufficient":
        return jsonify({"error": "Insufficient token balance"}), 400
    _sync_creator_balance_async(creator_id, result["creatorEarned"], result["creatorLastOnChain"])
    return jsonify({"collected": True})


@app.route("/charge-view", methods=["POST"])
def charge_view():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    viewer_id = data.get("viewerId")
    creator_id = data.get("creatorId")
    if not viewer_id or not creator_id:
        return jsonify({"error": "viewerId and creatorId are required"}), 400
    if uid != viewer_id:
        return jsonify({"error": "Forbidden: caller must be the viewer"}), 403

    VIEW_PRICE = 1
    VIEW_EARNING = 0.5
    viewer_ref = firestore_db.collection("tokenBalances").document(viewer_id)
    creator_ref = firestore_db.collection("tokenBalances").document(creator_id)
    platform_ref = firestore_db.collection("tokenBalances").document("PLATFORM")

    @fb_firestore.transactional
    def run(txn):
        viewer_snap = viewer_ref.get(transaction=txn)
        vw_pur, vw_earn = read_balances(viewer_snap.to_dict() if viewer_snap.exists else {})
        try:
            new_viewer_pur, _ = spend_purchased(vw_pur, vw_earn, VIEW_PRICE)
        except InsufficientFunds:
            return {"status": "insufficient"}

        creator_snap = creator_ref.get(transaction=txn)
        creator_data = creator_snap.to_dict() if creator_snap.exists else {}
        cre_pur, cre_earn = read_balances(creator_data)
        _, new_cre_earn = credit_earned(cre_pur, cre_earn, VIEW_EARNING)
        creator_last_on_chain = creator_data.get("lastOnChainBalance", 0)

        platform_snap = platform_ref.get(transaction=txn)
        platform_balance = (platform_snap.to_dict() or {}).get("balance", 0) if platform_snap.exists else 0

        txn.set(viewer_ref, {"purchasedBalance": new_viewer_pur}, merge=True)
        # Persist purchasedBalance too so a legacy/un-migrated creator doc self-migrates here.
        txn.set(creator_ref, {"purchasedBalance": cre_pur, "earnedBalance": new_cre_earn, "lastOnChainBalance": creator_last_on_chain}, merge=True)
        txn.set(platform_ref, {"balance": platform_balance + (VIEW_PRICE - VIEW_EARNING)}, merge=True)
        txn.set(firestore_db.collection("tokenTransactions").document(),
                token_ledger_row(viewer_id, "purchased", -VIEW_PRICE, "view_spend", related_user_id=creator_id))
        txn.set(firestore_db.collection("tokenTransactions").document(),
                token_ledger_row(creator_id, "earned", VIEW_EARNING, "view_earning", related_user_id=viewer_id))
        return {"status": "ok", "viewerPurchased": new_viewer_pur, "creatorEarned": new_cre_earn, "creatorLastOnChain": creator_last_on_chain}

    result = run(firestore_db.transaction())
    if result["status"] == "insufficient":
        return jsonify({"error": "Insufficient token balance"}), 400
    _sync_creator_balance_async(creator_id, result["creatorEarned"], result["creatorLastOnChain"])
    return jsonify({"viewerBalance": result["viewerPurchased"], "creatorBalance": result["creatorEarned"]})


# --- Non-custodial rebuild: view credits (spend-only) + earnings (USD) -----
# --- Apple In-App Purchase: token top-ups -----------------------------------
# IAP is the ONLY App-Store-compliant way to sell digital tokens on iOS
# (Guideline 3.1.1). The client completes the StoreKit purchase and POSTs the
# receipt here; we verify it with Apple, credit the buyer's LIVE spendable
# balance — tokenBalances.purchasedBalance, the SAME bucket /collect-post and
# /charge-view debit and the Stripe checkout credits — and record it on
# tokenTransactions. Idempotent per Apple transaction id (iapPurchases/{id},
# first-write-wins) so a replayed/retried/shared receipt never double-credits.
# The SERVER is the source of truth for how many tokens a product grants — the
# client's productId is looked up here, its amounts are never trusted.
# NOTE: the viewCredits/earnings ledgers are the not-yet-live non-custodial
# layer; IAP intentionally funds the live purchasedBalance so bought tokens are
# immediately spendable on collect/view. Revisit if spend moves to viewCredits.

APPLE_BUNDLE_ID = os.getenv("APPLE_BUNDLE_ID", "com.saclam.glass-mobile")
APPLE_VERIFY_RECEIPT_PROD = "https://buy.itunes.apple.com/verifyReceipt"
APPLE_VERIFY_RECEIPT_SANDBOX = "https://sandbox.itunes.apple.com/verifyReceipt"

# productId -> tokens granted (credited to purchasedBalance). Prices/currency
# are set in App Store Connect; only the token grant lives here. Product ids
# must match the consumables created in App Store Connect.
IAP_PRODUCTS = {
    "com.saclam.glass-mobile.viewcredits.small": 1000,
    "com.saclam.glass-mobile.viewcredits.medium": 5500,
    "com.saclam.glass-mobile.viewcredits.large": 12000,
}


def _apple_verify_receipt(receipt_data):
    """Verify a base64 App Store receipt with Apple. Tries production first and
    falls back to sandbox on status 21007 (Apple's documented flow, required so
    sandbox/TestFlight receipts validate). Returns Apple's parsed JSON."""
    import requests as _requests

    body = {"receipt-data": receipt_data}
    shared_secret = os.getenv("APPLE_SHARED_SECRET")
    if shared_secret:
        body["password"] = shared_secret
    resp = _requests.post(APPLE_VERIFY_RECEIPT_PROD, json=body, timeout=30)
    payload = resp.json()
    if payload.get("status") == 21007:  # sandbox receipt sent to production
        resp = _requests.post(APPLE_VERIFY_RECEIPT_SANDBOX, json=body, timeout=30)
        payload = resp.json()
    return payload


@app.route("/iap/validate", methods=["POST"])
def iap_validate():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    receipt_data = data.get("receipt")
    product_id = data.get("productId")
    if not receipt_data or not product_id:
        return jsonify({"error": "receipt and productId are required"}), 400

    tokens = IAP_PRODUCTS.get(product_id)
    if not tokens:
        return jsonify({"error": "unknown_product"}), 400

    try:
        payload = _apple_verify_receipt(receipt_data)
    except Exception as e:
        print(f"[iap] verifyReceipt call failed for {uid}: {e}", flush=True)
        return jsonify({"error": "verify_failed"}), 502

    if payload.get("status") != 0:
        print(f"[iap] receipt invalid for {uid}: status={payload.get('status')}", flush=True)
        return jsonify({"error": "invalid_receipt"}), 400

    receipt = payload.get("receipt", {}) or {}
    # Anti-cross-app: the receipt's bundle id must be ours.
    if receipt.get("bundle_id") != APPLE_BUNDLE_ID:
        print(f"[iap] bundle mismatch for {uid}: {receipt.get('bundle_id')!r}", flush=True)
        return jsonify({"error": "invalid_receipt"}), 400

    # Consumables appear under in_app; find the transaction(s) for this product
    # and take the most recent by purchase time.
    in_app = receipt.get("in_app") or payload.get("latest_receipt_info") or []
    matching = [t for t in in_app if t.get("product_id") == product_id]
    if not matching:
        return jsonify({"error": "product_not_in_receipt"}), 400
    latest = max(matching, key=lambda t: int(t.get("purchase_date_ms", "0") or "0"))
    transaction_id = latest.get("transaction_id")
    if not transaction_id:
        return jsonify({"error": "invalid_receipt"}), 400

    purchase_ref = firestore_db.collection("iapPurchases").document(str(transaction_id))
    balance_ref = firestore_db.collection("tokenBalances").document(uid)

    @fb_firestore.transactional
    def run(txn):
        bal_snap = balance_ref.get(transaction=txn)
        purchased = (bal_snap.to_dict() or {}).get("purchasedBalance", 0) if bal_snap.exists else 0
        # First-write-wins idempotency: this exact Apple transaction is redeemable once.
        if purchase_ref.get(transaction=txn).exists:
            return {"status": "already_processed", "balance": purchased}
        new_purchased = purchased + tokens
        txn.set(balance_ref, {"purchasedBalance": new_purchased}, merge=True)
        txn.set(purchase_ref, {
            "uid": uid,
            "productId": product_id,
            "tokens": tokens,
            "transactionId": str(transaction_id),
            "createdAt": datetime.now(timezone.utc),
        })
        txn.set(
            firestore_db.collection("tokenTransactions").document(),
            token_ledger_row(uid, "purchased", tokens, "purchase"),
        )
        return {"status": "ok", "balance": new_purchased}

    result = run(firestore_db.transaction())
    return jsonify({"success": True, **result})


# Keystone: viewCredits and earnings are separate collections/ledgers. This
# endpoint ONLY debits the viewer's viewCredits and ONLY credits the
# creator's earnings — it never writes the viewer's earnings or the
# creator's viewCredits, so no path bridges a single user's two systems.

@app.route("/view/spend", methods=["POST"])
def view_spend():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    token_id = data.get("tokenId")
    view_nonce = data.get("viewNonce")
    if token_id is None:
        return jsonify({"error": "tokenId is required"}), 400
    if not view_nonce:
        return jsonify({"error": "viewNonce is required"}), 400

    viewer_id = uid
    token_id_str = str(token_id)
    # Creator is derived from the post doc server-side (never trusted from the
    # request body) so a caller can't name themselves creator and launder
    # non-refundable view-credits into withdrawable earnings.
    post_ref = firestore_db.collection("posts").document(token_id_str)
    viewer_ref = firestore_db.collection("viewCredits").document(viewer_id)
    dedup_ref = firestore_db.collection("viewSpends").document(f"{token_id_str}_{viewer_id}_{view_nonce}")

    @fb_firestore.transactional
    def run(txn):
        # Idempotency: a client-supplied per-view nonce. Views are legitimately
        # repeatable, so we dedup on (tokenId, viewer, nonce), not permanently.
        if dedup_ref.get(transaction=txn).exists:
            return {"status": "deduped"}

        post_snap = post_ref.get(transaction=txn)
        if not post_snap.exists:
            return {"status": "post_not_found"}
        creator_id = (post_snap.to_dict() or {}).get("userId")
        if not creator_id:
            return {"status": "post_not_found"}
        if creator_id == viewer_id:
            return {"status": "self_view"}

        creator_ref = firestore_db.collection("earnings").document(creator_id)

        viewer_snap = viewer_ref.get(transaction=txn)
        balance = (viewer_snap.to_dict() or {}).get("balance", 0) if viewer_snap.exists else 0
        try:
            new_balance = spend_view_credits(balance, 1)
        except InsufficientCredits:
            return {"status": "insufficient"}

        creator_snap = creator_ref.get(transaction=txn)
        creator_data = creator_snap.to_dict() if creator_snap.exists else {}
        available_usd = creator_data.get("availableUsd", 0)
        lifetime_usd = creator_data.get("lifetimeUsd", 0)
        delta_usd = creator_earning_usd(1)
        new_available_usd, new_lifetime_usd = accrue_earning_usd(available_usd, lifetime_usd, delta_usd)

        # Viewer: debit viewCredits only.
        txn.set(viewer_ref, {"balance": new_balance}, merge=True)
        # Creator: credit earnings only.
        txn.set(creator_ref, {"availableUsd": new_available_usd, "lifetimeUsd": new_lifetime_usd}, merge=True)
        # Idempotency marker for this exact view action.
        txn.set(dedup_ref, {"viewerId": viewer_id, "tokenId": token_id_str,
                            "createdAt": datetime.now(timezone.utc)})

        txn.set(firestore_db.collection("viewCreditLedger").document(),
                view_credit_row(viewer_id, -1, "view_spend", token_id=token_id_str))
        txn.set(firestore_db.collection("earningsLedger").document(),
                earning_row(creator_id, delta_usd, "view_earning", related_uid=viewer_id, token_id=token_id_str))
        return {"status": "ok", "balance": new_balance, "availableUsd": new_available_usd, "lifetimeUsd": new_lifetime_usd}

    result = run(firestore_db.transaction())
    status = result["status"]
    if status == "deduped":
        return jsonify({"deduped": True})
    if status == "post_not_found":
        return jsonify({"error": "post not found"}), 404
    if status == "self_view":
        return jsonify({"error": "cannot earn from your own post"}), 400
    if status == "insufficient":
        return jsonify({"error": "insufficient"}), 402
    return jsonify({"balance": result["balance"]})


@app.route("/earnings/summary", methods=["GET"])
def earnings_summary():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    snap = firestore_db.collection("earnings").document(uid).get()
    data = snap.to_dict() if snap.exists else {}
    return jsonify({
        "availableUsd": data.get("availableUsd", 0),
        "lifetimeUsd": data.get("lifetimeUsd", 0),
    })


# Keystone: /earnings/cash-out only ever touches `earnings` (never
# `viewCredits`) — it settles a creator's own USD earnings out to their own
# wallet via a licensed payout provider. It never reads or writes viewCredits,
# so non-refundable view-credit spend can never be laundered into a payout.
@app.route("/earnings/cash-out", methods=["POST"])
def earnings_cash_out():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    user_doc = firestore_db.collection("users").document(uid).get()
    user_data = user_doc.to_dict() if user_doc.exists else {}

    provider_name = os.getenv("PAYOUT_PROVIDER", "fake").strip().lower() or "fake"

    # `recipient` is what deliver() targets. Its meaning is provider-specific:
    # for Stripe it's the creator's connected-account id (acct_...) and the KYC
    # gate is the account being payouts_enabled (live-read, no webhook needed);
    # for Bridge/Crossmint it's the creator's wallet address and the gate is the
    # stored payoutKycStatus == "verified".
    if provider_name == "stripe":
        recipient = user_data.get("stripeConnectAccountId")
        if not recipient:
            return jsonify({"error": "wallet_required"}), 400
        try:
            import stripe

            acct = stripe.Account.retrieve(recipient)
            if not acct.get("payouts_enabled"):
                return jsonify({"error": "kyc_required"}), 403
        except Exception as e:
            print(f"[payout] stripe cash-out gate retrieve failed for {uid}: {e}", flush=True)
            return jsonify({"error": "kyc_required"}), 403
    else:
        recipient = user_data.get("walletAddress")
        if not recipient:
            return jsonify({"error": "wallet_required"}), 400
        if user_data.get("payoutKycStatus") != "verified":
            return jsonify({"error": "kyc_required"}), 403

    data = request.get_json(silent=True) or {}
    requested = data.get("amountUsd")

    earnings_ref = firestore_db.collection("earnings").document(uid)
    earnings_snap = earnings_ref.get()
    earnings_data = earnings_snap.to_dict() if earnings_snap.exists else {}
    available_usd = earnings_data.get("availableUsd", 0)

    if requested == "all":
        amount_usd = available_usd
    else:
        try:
            amount_usd = float(requested)
        except (TypeError, ValueError):
            return jsonify({"error": "amountUsd is required"}), 400

    # Reject non-finite (NaN/inf) or non-positive amounts BEFORE any provider
    # call or transaction. NaN compares False to everything, so without this a
    # NaN amount slips past the positivity/insufficient checks below and
    # settle_earning_usd would write NaN to availableUsd, permanently breaking
    # the balance ceiling. (economy_v2 also guards this — defense in depth.)
    if not math.isfinite(amount_usd) or amount_usd <= 0:
        return jsonify({"error": "invalid amount"}), 400
    if amount_usd > available_usd:
        return jsonify({"error": "insufficient_earnings"}), 402

    # The provider call actually moves money in the real implementation. With
    # the FAKE provider this is a no-op, so calling deliver() before the
    # transactional settle below is safe for now. In the REAL implementation
    # (Stripe/Bridge), this ordering needs the same care as the legacy
    # custodial withdraw path: either reserve the earnings (debit/hold) BEFORE
    # calling deliver() and refund on provider failure, or reconcile
    # after-the-fact against the provider's transfer status — a bare
    # "deliver then settle" is only correct because the fake never fails and
    # never actually moves funds. Flagged for the real-wiring phase.
    provider = get_payout_provider()
    # `bridgeCustomerId` is the creator's Bridge customer id, used as
    # `on_behalf_of` on the transfer. It will be None until the (separate,
    # not-yet-built) creator -> Bridge-customer/KYC onboarding flow exists;
    # in production Bridge itself will reject transfers with no/unverified
    # on_behalf_of, which is the correct failure mode until that flow ships.
    bridge_customer_id = user_data.get("bridgeCustomerId")
    # Wrap ONLY the provider call. The transactional settle below runs solely
    # on a successful deliver(). For the Crossmint provider, deliver() raises
    # (RuntimeError) if the recipient's KYC is still processing after its
    # internal retry loop exhausts — this is BEFORE the earnings-settle
    # transaction, so no money has moved and no ledger row was written, i.e.
    # nothing to undo on the error path. Return a clean, actionable status
    # instead of an unhandled 500: a KYC-pending failure is retriable (409
    # "try again shortly"); any other provider failure is a 502.
    try:
        payout_result = provider.deliver(
            recipient, amount_usd, "USDC", on_behalf_of=bridge_customer_id
        )
    except Exception as e:
        # Log the full provider error server-side only. Do NOT echo it back to
        # the client — the raw Crossmint/provider exception text can contain
        # recipient PII, wallet details, or internal API error bodies (security
        # review: MEDIUM, PII/internal-detail leak). The substring inspection
        # of str(e) below stays server-side and is used ONLY to pick the status
        # code; the message itself is never returned.
        print(f"[payout] cash-out deliver failed for {uid}: {e}", flush=True)
        lowered = str(e).lower()
        if any(marker in lowered for marker in ("kyc", "processing", "in progress")):
            return jsonify({"error": "payout_pending"}), 409
        return jsonify({"error": "payout_failed"}), 502

    @fb_firestore.transactional
    def run(txn):
        snap = earnings_ref.get(transaction=txn)
        current_available = (snap.to_dict() or {}).get("availableUsd", 0) if snap.exists else 0
        try:
            new_available = settle_earning_usd(current_available, amount_usd)
        except InsufficientEarnings:
            return {"status": "insufficient"}

        txn.set(earnings_ref, {"availableUsd": new_available}, merge=True)
        txn.set(
            firestore_db.collection("earningsLedger").document(),
            earning_row(
                uid,
                -amount_usd,
                "payout",
                payout={
                    "provider": provider_name,
                    "providerRef": payout_result["providerRef"],
                    "chain": payout_result["chain"],
                    "asset": payout_result["asset"],
                    "amount": payout_result["amount"],
                    "marketRateUsd": payout_result["marketRateUsd"],
                    # For real providers (Bridge) this is None/pending at
                    # write time — the on-chain tx hash only arrives later
                    # via the (not-yet-built) settlement webhook, which is a
                    # separate follow-on task. The earnings settle still
                    # happens transactionally regardless of pending status.
                    "settlementTxHash": payout_result["settlementTxHash"],
                    "status": payout_result.get("status", "settled"),
                },
            ),
        )
        return {"status": "ok", "availableUsd": new_available}

    result = run(firestore_db.transaction())
    if result["status"] == "insufficient":
        return jsonify({"error": "insufficient_earnings"}), 402

    return jsonify({
        "settlementTxHash": payout_result["settlementTxHash"],
        "status": payout_result.get("status", "settled"),
        "availableUsd": result["availableUsd"],
    })


# Payout recipient onboarding. Branches on PAYOUT_PROVIDER:
#
#   - "crossmint": Crossmint's `regulated-transfer` transactionType rejects
#     raw addresses — it can only pay a Crossmint-managed wallet OWNED by a
#     registered Crossmint user (see payout_provider.py's module docstring
#     and CrossmintPayoutProvider docstring for the full rationale). So this
#     branch (1) registers the creator as a Crossmint user
#     (`crossmint_register_user`), then (2) creates a Crossmint-managed
#     wallet owned by them (`crossmint_create_recipient_wallet`), and stores
#     the resulting wallet address as the creator's own `walletAddress` —
#     that's the address /earnings/cash-out pays out to.
#
#     RULING — payoutKycStatus for Crossmint: Crossmint enforces KYC/AML on
#     the recipient at TRANSFER time (not at onboarding time), so unlike
#     Bridge there is no separate "kyc approved" signal this endpoint could
#     wait on. glas's own `payoutKycStatus == "verified"` gate is therefore
#     SECONDARY for the Crossmint provider — we set it to "verified" here,
#     immediately after successful user+wallet creation, purely so
#     /earnings/cash-out's gate doesn't block a creator who has completed
#     everything glas controls. Crossmint's own KYC/AML check at transfer
#     time (and CrossmintPayoutProvider.deliver()'s KYC-pending retry) is
#     the actual enforcement mechanism from here on.
#
#   - default/"bridge": unchanged legacy Bridge KYC-link flow. This endpoint
#     only ever STARTS Bridge KYC; it never itself sets payoutKycStatus to
#     "verified" — creates the `bridgeCustomerId` + `payoutKycStatus` fields
#     on `users/{uid}` that /earnings/cash-out gates on
#     (`payoutKycStatus == "verified"`) and uses (`bridgeCustomerId` as
#     `on_behalf_of`).
@app.route("/payout/onboard", methods=["POST"])
def payout_onboard():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    provider_name = os.getenv("PAYOUT_PROVIDER", "fake").strip().lower() or "fake"

    if provider_name == "stripe":
        # Stripe stablecoin payouts are a Connect feature: the creator gets an
        # Express connected account and completes KYC + links their own crypto
        # wallet inside Stripe's hosted onboarding (we never collect the
        # wallet). Reuse an existing account on re-onboard (idempotent).
        email = (data.get("email") or "").strip() or _user_email(uid)
        if not email:
            return jsonify({"error": "email is required"}), 400
        country = (data.get("country") or "US").strip() or "US"

        existing_doc = firestore_db.collection("users").document(uid).get()
        existing_account = (
            (existing_doc.to_dict() or {}).get("stripeConnectAccountId")
            if existing_doc.exists
            else None
        )
        try:
            account_id = existing_account or stripe_create_connect_account(
                email, country, metadata={"uid": uid}
            )
            if not existing_account:
                firestore_db.collection("users").document(uid).set(
                    {"stripeConnectAccountId": account_id}, merge=True
                )
            base = (os.getenv("PUBLIC_BASE_URL") or request.host_url).rstrip("/")
            onboarding_url = stripe_create_account_link(
                account_id,
                refresh_url=f"{base}/payout/refresh",
                return_url=f"{base}/payout/return",
            )
        except Exception as e:
            print(f"[payout] stripe onboard failed for {uid}: {e}", flush=True)
            return jsonify({"error": "stripe_onboarding_failed"}), 502

        return jsonify(
            {"onboardingUrl": onboarding_url, "stripeConnectAccountId": account_id}
        )

    if provider_name == "crossmint":
        email = (data.get("email") or "").strip() or _user_email(uid)
        first_name = (data.get("firstName") or "").strip()
        last_name = (data.get("lastName") or "").strip()
        dob = (data.get("dob") or "").strip()
        country = (data.get("country") or "US").strip() or "US"

        if not email:
            return jsonify({"error": "email is required"}), 400
        if not first_name:
            return jsonify({"error": "firstName is required"}), 400
        if not last_name:
            return jsonify({"error": "lastName is required"}), 400
        if not dob:
            return jsonify({"error": "dob is required"}), 400

        try:
            crossmint_register_user(email, first_name, last_name, dob, country)
            wallet_address = crossmint_create_recipient_wallet(email)
        except Exception as e:
            return jsonify({"error": f"crossmint_onboarding_failed: {e}"}), 502

        firestore_db.collection("users").document(uid).set(
            {
                "walletAddress": wallet_address,
                "crossmintUserLocator": "email:" + email,
                # See RULING above — Crossmint KYCs at transfer time, so
                # glas's gate is secondary for this provider.
                "payoutKycStatus": "verified",
            },
            merge=True,
        )

        return jsonify({"walletAddress": wallet_address, "status": "onboarded"})

    # Default/"bridge" path — unchanged.
    full_name = (data.get("fullName") or "").strip()
    if not full_name:
        return jsonify({"error": "fullName is required"}), 400

    email = (data.get("email") or "").strip() or _user_email(uid)
    if not email:
        return jsonify({"error": "email is required"}), 400

    try:
        kyc = create_bridge_kyc_link(full_name, email)
    except Exception as e:
        return jsonify({"error": f"bridge_kyc_link_failed: {e}"}), 502

    # Mapping note: Bridge's kyc_status is one of
    # not_started|under_review|incomplete|approved|rejected. We persist the
    # RAW Bridge status onto payoutKycStatus here — we do NOT translate it to
    # "verified", even when Bridge already reports "approved". The
    # /earnings/cash-out gate checks for the literal string "verified", which
    # only the (separate, not-yet-built) KYC webhook (follow-on task P3) is
    # allowed to set, once it has independently confirmed approval. This
    # keeps /payout/onboard from ever being able to open the cash-out gate by
    # itself.
    firestore_db.collection("users").document(uid).set(
        {
            "bridgeCustomerId": kyc["customerId"],
            "payoutKycStatus": kyc["kycStatus"],
        },
        merge=True,
    )

    return jsonify({"kycLink": kyc["kycLink"], "kycStatus": kyc["kycStatus"]})


@app.route("/payout/status", methods=["GET"])
def payout_status():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    user_doc = firestore_db.collection("users").document(uid).get()
    user_data = user_doc.to_dict() if user_doc.exists else {}

    provider_name = os.getenv("PAYOUT_PROVIDER", "fake").strip().lower() or "fake"
    if provider_name == "stripe":
        # Live-read the connected account so this works without the (follow-on)
        # account.updated webhook: payouts_enabled == KYC done + wallet linked.
        account_id = user_data.get("stripeConnectAccountId")
        payouts_enabled = False
        if account_id:
            try:
                import stripe

                acct = stripe.Account.retrieve(account_id)
                payouts_enabled = bool(acct.get("payouts_enabled"))
            except Exception as e:
                print(f"[payout] stripe status retrieve failed for {uid}: {e}", flush=True)
        return jsonify({
            "payoutKycStatus": (
                "verified" if payouts_enabled else ("pending" if account_id else None)
            ),
            "hasWallet": payouts_enabled,
        })

    return jsonify({
        "payoutKycStatus": user_data.get("payoutKycStatus"),
        "hasWallet": bool(user_data.get("walletAddress")),
    })


@app.route("/payout/return", methods=["GET"])
def payout_return():
    """Landing page after a creator finishes Stripe's hosted onboarding.
    Stripe redirects the browser here; the app re-checks /payout/status."""
    return (
        "<html><body style='font-family:-apple-system,sans-serif;text-align:center;"
        "padding:48px 24px'><h2>You're all set</h2><p>Return to the Glas app to cash "
        "out your earnings.</p></body></html>",
        200,
        {"Content-Type": "text/html"},
    )


@app.route("/payout/refresh", methods=["GET"])
def payout_refresh():
    """Hit if a Stripe onboarding link expires before completion."""
    return (
        "<html><body style='font-family:-apple-system,sans-serif;text-align:center;"
        "padding:48px 24px'><h2>Link expired</h2><p>Return to the Glas app and tap "
        "&ldquo;Set up cash out&rdquo; again.</p></body></html>",
        200,
        {"Content-Type": "text/html"},
    )


@app.route("/webhooks/bridge", methods=["POST"])
def webhooks_bridge():
    """Bridge webhook receiver (follow-on task P3 referenced in
    /payout/onboard's comment above). This endpoint is the ONLY writer
    allowed to flip a user's `payoutKycStatus` to `"verified"`, which
    unlocks real payouts via /earnings/cash-out — so signature verification
    MUST run over the RAW body and MUST fail closed. A forgeable webhook
    here is unlimited fraudulent payouts.

    No Firebase auth token here (Bridge is not a logged-in user) — the RSA
    signature (verified against BRIDGE_WEBHOOK_PUBLIC_KEY) is the entire
    trust boundary for this route.
    """
    raw_body = request.get_data()  # RAW bytes — verification MUST run over
    # exactly what Bridge signed, never a re-parsed/re-serialized body.
    signature_header = request.headers.get("X-Webhook-Signature")

    if not verify_bridge_webhook(raw_body, signature_header):
        return jsonify({"error": "invalid_signature"}), 401

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    try:
        event = json.loads(raw_body)
    except (ValueError, TypeError):
        return jsonify({"error": "invalid_json"}), 400

    event_type = event.get("type")
    # Wire-up note: the exact envelope key Bridge nests event fields under is
    # unconfirmed against a real payload (spec says "an object with
    # fields"). Accept either a nested `object` dict or a flat payload with
    # `type` alongside the fields themselves — confirm against a real Bridge
    # webhook before relying on this in production.
    obj = event.get("object") if isinstance(event.get("object"), dict) else event

    if event_type in ("kyc_link.updated", "customer.updated"):
        kyc_status = obj.get("kyc_status")
        customer_id = obj.get("customer_id")
        if customer_id and kyc_status:
            query = (
                firestore_db.collection("users")
                .where("bridgeCustomerId", "==", customer_id)
                .limit(1)
            )
            docs = list(query.stream())
            if docs:
                # ONLY "approved" ever maps to "verified". Any other status
                # (rejected/under_review/incomplete/...) is persisted
                # verbatim, so a later rejection DOWNGRADES a previously
                # verified user rather than leaving a stale "verified".
                new_status = "verified" if kyc_status == "approved" else kyc_status
                docs[0].reference.set({"payoutKycStatus": new_status}, merge=True)
        return jsonify({"ok": True})

    if event_type == "transfer.updated":
        transfer_id = obj.get("id")
        state = obj.get("state")
        # Wire-up note: Bridge's exact field name for the on-chain
        # settlement tx hash is NOT confirmed against a real
        # `transfer.updated` payload. Try the plausible candidates (top
        # level and nested under a `receipt`) and store whichever is
        # present, else leave it unset. CONFIRM against a real webhook
        # payload before relying on this in production.
        receipt = obj.get("receipt") or {}
        tx_hash = (
            obj.get("destination_tx_hash")
            or obj.get("transaction_hash")
            or receipt.get("destination_tx_hash")
            or receipt.get("transaction_hash")
        )
        if transfer_id:
            query = (
                firestore_db.collection("earningsLedger")
                .where("payout.providerRef", "==", transfer_id)
                .limit(1)
            )
            docs = list(query.stream())
            if docs:
                update = {}
                if state is not None:
                    update["payout.status"] = state
                if tx_hash is not None:
                    update["payout.settlementTxHash"] = tx_hash
                if update:
                    docs[0].reference.update(update)
        return jsonify({"ok": True})

    # Unknown event types: ack, no-op.
    return jsonify({"ok": True})


@app.route("/webhooks/crossmint", methods=["POST"])
def webhooks_crossmint():
    """Crossmint webhook receiver (Svix signature scheme) — the counterpart
    to /webhooks/bridge above for the CrossmintPayoutProvider. This route's
    ONLY job right now is back-filling `payout.settlementTxHash` +
    `payout.status` on an `earningsLedger` row once Crossmint confirms a
    transfer on-chain. No Firebase auth token here (Crossmint is not a
    logged-in user) — the Svix HMAC signature (verified against
    CROSSMINT_WEBHOOK_SECRET) is the entire trust boundary for this route,
    so verification MUST run over the RAW body and MUST fail closed.
    """
    raw_body = request.get_data()  # RAW bytes — verification MUST run over
    # exactly what Crossmint signed, never a re-parsed/re-serialized body.

    if not verify_crossmint_webhook(raw_body, request.headers):
        return jsonify({"error": "invalid_signature"}), 401

    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    try:
        event = json.loads(raw_body)
    except (ValueError, TypeError):
        return jsonify({"error": "invalid_json"}), 400

    # Wire-up note: Crossmint's exact event envelope/type strings and
    # payload field names are NOT confirmed against a real webhook payload
    # (their transfer response shape is documented — the webhook event
    # shape is not, as of this writing). This handles the transfer/
    # transaction-updated case best-effort with guards, so any missing/
    # unexpected field is a safe no-op rather than a crash. CONFIRM against
    # a real Crossmint webhook before relying on this in production.
    event_type = event.get("type") or event.get("event") or ""
    obj = event.get("data") if isinstance(event.get("data"), dict) else event

    is_transfer_event = (
        isinstance(event_type, str)
        and ("transfer" in event_type or "transaction" in event_type)
    )
    if is_transfer_event:
        # Plausible id field names for "the transfer this event is about" —
        # try the most likely candidates and no-op if none are present.
        transfer_id = obj.get("id") or obj.get("transferId") or obj.get("transactionId")
        status = obj.get("status")
        on_chain = obj.get("onChain") if isinstance(obj.get("onChain"), dict) else {}
        tx_hash = on_chain.get("txId") or obj.get("txId") or obj.get("transactionHash")

        if transfer_id:
            query = (
                firestore_db.collection("earningsLedger")
                .where("payout.providerRef", "==", transfer_id)
                .limit(1)
            )
            docs = list(query.stream())
            if docs:
                update = {}
                if status is not None:
                    update["payout.status"] = status
                if tx_hash is not None:
                    update["payout.settlementTxHash"] = tx_hash
                if update:
                    docs[0].reference.update(update)
        return jsonify({"ok": True})

    # Unknown event types: ack, no-op.
    return jsonify({"ok": True})


@app.route("/view/balance", methods=["GET"])
def view_balance():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    snap = firestore_db.collection("viewCredits").document(uid).get()
    data = snap.to_dict() if snap.exists else {}
    return jsonify({"balance": data.get("balance", 0)})


WALLET_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")


@app.route("/wallet/register", methods=["POST"])
def register_wallet_address():
    uid = verify_firebase_token(request)
    if not uid:
        return jsonify({"error": "Missing or invalid authorization token"}), 401
    if not firestore_db:
        return jsonify({"error": "Firebase not configured on server"}), 500

    data = request.get_json(silent=True) or {}
    wallet_address = data.get("walletAddress")
    if not wallet_address or not WALLET_ADDRESS_RE.match(wallet_address):
        return jsonify({"error": "Invalid walletAddress"}), 400

    firestore_db.collection("users").document(uid).set(
        {"walletAddress": wallet_address}, merge=True
    )
    return jsonify({"walletAddress": wallet_address})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8765))
    app.run(host="0.0.0.0", port=port, threaded=True)
