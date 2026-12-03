"""Pins migration_lib.hashing against server.py's real implementation.

Never imports `server` (that would connect to a live Firebase project and a
live Ethereum RPC as a side effect -- see
migration_lib/hashing.py's module docstring). Instead, extracts and
compiles ONLY the `compute_user_id_hash` function from server.py's source
text via the `ast` module, so this test can never silently pass while the
two implementations have actually drifted apart.
"""

import ast
from pathlib import Path

import pytest
from migration_lib.hashing import compute_user_id_hash, platform_wallet_hash
from web3 import Web3

SERVER_PY = Path(__file__).resolve().parent.parent.parent / "server.py"

# Independently computed once (see this test file's history / PR) via
# `Web3.keccak(text="__PLATFORM__").hex()` -- a fixed expected value, not
# derived from the code under test, so this test can't trivially pass by
# tautology.
EXPECTED_PLATFORM_HASH_HEX = (
    "bf59f816c4a1934a517c24c60983eb42dff92b424fe4e08ca6d0031135f09fac"
)


def _load_real_compute_user_id_hash():
    """Extracts and compiles server.py's compute_user_id_hash in isolation.

    Returns:
        The real `compute_user_id_hash` function object, executed in a
        minimal namespace -- never via `import server` (see module
        docstring).
    """
    source = SERVER_PY.read_text()
    tree = ast.parse(source, filename=str(SERVER_PY))
    func_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "compute_user_id_hash"
    )
    isolated_module = ast.Module(body=[func_node], type_ignores=[])
    ast.fix_missing_locations(isolated_module)
    code = compile(isolated_module, filename=str(SERVER_PY), mode="exec")
    namespace = {"Web3": Web3}
    exec(code, namespace)  # noqa: S102 -- isolated, test-only, no untrusted input
    return namespace["compute_user_id_hash"]


def test_server_py_still_defines_compute_user_id_hash():
    """Sanity check the extraction itself found the real function (if this
    fails, server.py's function was renamed/removed and this whole pinning
    test needs updating, not silently skipped)."""
    assert _load_real_compute_user_id_hash() is not None


@pytest.mark.parametrize(
    "user_id",
    [
        "user1",
        "abc123",
        "",
        "a" * 64,
        "firebase-uid-xyz-0001",
        "ユーザー",
        "user.with.dots@example.com",
    ],
)
def test_matches_real_server_implementation(user_id):
    real_compute_user_id_hash = _load_real_compute_user_id_hash()
    assert compute_user_id_hash(user_id) == real_compute_user_id_hash(user_id)


def test_platform_wallet_hash_matches_independent_computation():
    assert platform_wallet_hash().hex() == EXPECTED_PLATFORM_HASH_HEX
