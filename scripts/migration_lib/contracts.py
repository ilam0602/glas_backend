"""web3 connection and contract-loading helpers for the migration driver.

Source-side (V1) contracts use the LIVE ABI files at the authensnap_server
repo root (`AuthenSnap.json` / `Token.json` / `Glas.json`) -- opened
READ-ONLY. This script must never write to those files; they are live
production config that `server.py` also loads from (see
`scripts/migrate_contracts_v2.py`'s module docstring).

Target-side (V2) contracts use the ABI files this migration tooling owns at
`scripts/abis_v2/`, copied once from the compiled Hardhat artifacts in
`authensnap_sc` / `token_sc` (see `scripts/MIGRATION_RUNBOOK.md` step 0).
"""

import json
from pathlib import Path
from typing import Any

from web3 import Web3
from web3.contract import Contract

# authensnap_server/ -- two levels up from this file
# (scripts/migration_lib/contracts.py).
SERVER_ROOT = Path(__file__).resolve().parent.parent.parent
ABIS_V2_DIR = Path(__file__).resolve().parent.parent / "abis_v2"

_V1_ABI_FILENAMES = {
    "nft": "AuthenSnap.json",
    "token": "Token.json",
    "glas": "Glas.json",
}

_V2_ABI_FILENAMES = {
    "nft": "AuthenSnap.json",
    "token": "Token.json",
    "glas": "Glas.json",
}


def load_abi(path: Path) -> list[dict[str, Any]]:
    """Reads a Hardhat-style artifact JSON and returns its ABI list.

    Args:
        path: Path to the artifact JSON file.

    Returns:
        The contract's ABI list.

    Raises:
        FileNotFoundError: If `path` does not exist.
        KeyError: If the file has no top-level "abi" key.
    """
    with path.open("r") as handle:
        return json.load(handle)["abi"]


def load_v1_abi(contract_key: str) -> list[dict[str, Any]]:
    """Loads a V1 (source-chain) contract's ABI.

    Reads it from the server's live root ABI file -- read-only, never
    written to by this script.

    Args:
        contract_key: One of "nft", "token", "glas".

    Returns:
        The V1 contract's ABI list.
    """
    return load_abi(SERVER_ROOT / _V1_ABI_FILENAMES[contract_key])


def load_v2_abi(contract_key: str) -> list[dict[str, Any]]:
    """Loads a V2 (target-chain) contract's ABI from scripts/abis_v2/.

    Args:
        contract_key: One of "nft", "token", "glas".

    Returns:
        The V2 contract's ABI list.
    """
    return load_abi(ABIS_V2_DIR / _V2_ABI_FILENAMES[contract_key])


def connect(rpc_url: str) -> Web3:
    """Connects a Web3 instance to `rpc_url`.

    Args:
        rpc_url: The HTTP(S) RPC endpoint to connect to.

    Returns:
        An (unconnected-until-first-call) Web3 instance.
    """
    return Web3(Web3.HTTPProvider(rpc_url))


def get_contract(w3: Web3, address: str, abi: list[dict[str, Any]]) -> Contract:
    """Instantiates a checksummed contract object.

    Args:
        w3: The Web3 instance to bind the contract to.
        address: The contract's address (any case; will be checksummed).
        abi: The contract's ABI list.

    Returns:
        A bound web3 Contract object.
    """
    return w3.eth.contract(address=Web3.to_checksum_address(address), abi=abi)
