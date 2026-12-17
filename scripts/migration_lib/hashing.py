"""Replicates server.py's user-id hashing for the migration script.

This is a standalone copy, not an import of `authensnap_server.server`,
because importing that module connects to a LIVE Firebase project and a
LIVE Ethereum RPC (`w3.is_connected()`) as a side effect at import time --
something this migration tooling must never do incidentally, including
during tests.

`scripts/tests/test_hashing.py` pins behavioral equality against the real
`server.compute_user_id_hash` by parsing `server.py`'s source directly (via
the `ast` module) and executing only that one function in isolation --
never importing the full module -- so this copy can never silently drift
from the real implementation without a test failure.
"""

from web3 import Web3

# Matches the Token.sol/Glas.sol constant `PLATFORM_WALLET =
# keccak256("__PLATFORM__")` (see token_sc/contracts/Token.sol). Both
# contracts expose a `platformWalletHash()` pure getter that returns this
# same value on-chain; it is replicated here so planning can compute it
# without needing a live contract call, and the two are asserted equal in
# `scripts/tests/test_hashing.py` via a fake contract fixture.
_PLATFORM_WALLET_LITERAL = "__PLATFORM__"


def compute_user_id_hash(user_id: str) -> bytes:
    """Computes keccak256 hash of userId, matching the Solidity side.

    Mirrors Solidity's keccak256(abi.encodePacked(userId)) exactly, the
    same way `authensnap_server/server.py`'s `compute_user_id_hash` does.
    Must stay byte-for-byte identical to that function -- see this module's
    docstring for how that's pinned.

    Args:
        user_id: The off-chain Firebase user id.

    Returns:
        The 32-byte keccak256 hash, suitable for passing as a contract
        function's `bytes32 userIdHash` argument.
    """
    return Web3.keccak(text=user_id)


def platform_wallet_hash() -> bytes:
    """Computes the reserved platform bucket's keccak256 hash.

    Replicates `platformWalletHash()` on the V2 Token contract
    (`keccak256("__PLATFORM__")`), so the migration script can include the
    V1 platform wallet balance as one ordinary entry in a `migrateBatchCredit`
    batch without needing a live call to the target contract during
    planning.

    Returns:
        The 32-byte keccak256 hash of the literal string "__PLATFORM__".
    """
    return Web3.keccak(text=_PLATFORM_WALLET_LITERAL)
