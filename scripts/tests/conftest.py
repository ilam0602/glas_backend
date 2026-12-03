"""Shared fakes for scripts/migrate_contracts_v2.py tests.

NONE of these fakes ever perform a real network call or a real Firestore
call -- per this test suite's hard requirement, every test exercising the
execute path must use fakes, never a live RPC of any kind (not even a
read-only one against a real deployed contract).
"""

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from web3 import Web3

# Make `migration_lib` importable the same way migrate_contracts_v2.py does.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ---------------------------------------------------------------------------
# Fake contract
# ---------------------------------------------------------------------------


class FakeBoundCall:
    """Stand-in for a web3 bound contract function call."""

    def __init__(self, contract: "FakeContract", name: str, args: tuple, handler: dict):
        self._contract = contract
        self._name = name
        self._args = args
        self._handler = handler

    def call(self) -> Any:
        result = self._handler.get("result")
        return result(*self._args) if callable(result) else result

    def estimate_gas(self, tx: dict | None = None) -> int:
        gas = self._handler.get("gas", 100_000)
        return gas(*self._args) if callable(gas) else gas

    def build_transaction(self, tx: dict) -> dict:
        self._contract.send_log.append((self._name, self._args))
        return dict(tx)


class FakeContractFunctions:
    """Stand-in for `contract.functions`."""

    def __init__(self, contract: "FakeContract"):
        self._contract = contract

    def __getattr__(self, name: str) -> Callable[..., FakeBoundCall]:
        def _make_call(*args: Any) -> FakeBoundCall:
            handler = self._contract.handlers.get(name)
            if handler is None:
                raise AssertionError(
                    f"FakeContract has no handler registered for {name!r} "
                    f"(args={args}) -- register one via handlers[{name!r}]."
                )
            return FakeBoundCall(self._contract, name, args, handler)

        return _make_call


class FakeContract:
    """Minimal stand-in for a web3 Contract.

    Driven entirely by a `handlers` dict:
    `{function_name: {"result": value_or_callable, "gas": int_or_callable}}`.
    Records every `build_transaction` call (i.e. every attempted SEND) in
    `send_log`, so tests can assert nothing was ever sent.
    """

    def __init__(
        self,
        address: str = "0x00000000000000000000000000000000000000dE",
        handlers: dict | None = None,
    ):
        self.address = Web3.to_checksum_address(address)
        self.handlers = handlers or {}
        self.send_log: list[tuple[str, tuple]] = []
        self.functions = FakeContractFunctions(self)


# ---------------------------------------------------------------------------
# Fake web3 / signer
# ---------------------------------------------------------------------------


FAKE_SIGNER_ADDRESS = "0x500000000000000000000000000000000000000E"


class FakeAccount:
    """Stand-in for an eth_account LocalAccount."""

    def __init__(self, address: str = FAKE_SIGNER_ADDRESS, key: bytes = b"fakekey"):
        self.address = Web3.to_checksum_address(address)
        self.key = key


class FakeEthAccountNamespace:
    """Stand-in for `w3.eth.account` -- only `sign_transaction` is used by
    `TransactionSender`; `from_key` is provided for CLI-level tests."""

    def __init__(self, eth: "FakeEth", preset_account: FakeAccount | None = None):
        self._eth = eth
        self._preset_account = preset_account or FakeAccount()

    def sign_transaction(self, txn: dict, key: bytes) -> Any:
        self._eth.signed_transactions.append(txn)
        return _FakeSignedTx()

    def from_key(self, key: str) -> FakeAccount:
        return self._preset_account


class _FakeSignedTx:
    raw_transaction = b"fake-raw-transaction"


class _FakeTxHash:
    def __init__(self, value: str):
        self._value = value

    def hex(self) -> str:
        return self._value


class FakeEth:
    """Stand-in for `w3.eth`. Every call is purely in-memory."""

    def __init__(self, chain_id: int = 11155111, gas_price_wei: int = Web3.to_wei(10, "gwei")):
        self.chain_id = chain_id
        self.gas_price = gas_price_wei
        self._balances: dict[str, int] = {}
        self._nonce = 0
        self._tx_counter = 0
        self.receipts: dict[str, dict] = {}
        self.pending_receipt_errors: dict[str, Exception] = {}
        self.default_receipt_status = 1
        self.signed_transactions: list[dict] = []
        self.raw_sent: list[bytes] = []
        self.account = FakeEthAccountNamespace(self)

    def set_balance(self, address: str, wei: int) -> None:
        self._balances[address] = wei

    def get_balance(self, address: str) -> int:
        return self._balances.get(address, 0)

    def get_transaction_count(self, address: str, block_identifier: str | None = None) -> int:
        return self._nonce

    def get_block(self, identifier: str) -> dict:
        return {"baseFeePerGas": Web3.to_wei(1, "gwei")}

    def send_raw_transaction(self, raw: bytes) -> _FakeTxHash:
        self._tx_counter += 1
        tx_hash = f"0xfaketx{self._tx_counter:04d}"
        self.raw_sent.append(raw)
        self.receipts.setdefault(
            tx_hash, {"status": self.default_receipt_status, "blockNumber": self._tx_counter}
        )
        return _FakeTxHash(tx_hash)

    def wait_for_transaction_receipt(self, tx_hash: str, timeout: int | None = None) -> dict:
        return self.receipts[tx_hash]

    def get_transaction_receipt(self, tx_hash: str) -> dict:
        if tx_hash in self.pending_receipt_errors:
            raise self.pending_receipt_errors[tx_hash]
        if tx_hash not in self.receipts:
            raise LookupError(f"No fake receipt registered for {tx_hash}")
        return self.receipts[tx_hash]


class FakeWeb3:
    """Stand-in for a `web3.Web3` instance."""

    def __init__(self, eth: FakeEth | None = None):
        self.eth = eth or FakeEth()

    def to_wei(self, amount, unit: str):
        return Web3.to_wei(amount, unit)

    def from_wei(self, amount, unit: str):
        return Web3.from_wei(amount, unit)


# ---------------------------------------------------------------------------
# Fake Firestore
# ---------------------------------------------------------------------------


class FakeDocSnapshot:
    def __init__(self, doc_id: str, data: dict | None):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self) -> dict | None:
        return self._data


class FakeDocRef:
    def __init__(self, docs: dict, doc_id: str):
        self._docs = docs
        self._doc_id = doc_id

    def get(self) -> FakeDocSnapshot:
        return FakeDocSnapshot(self._doc_id, self._docs.get(self._doc_id))

    def set(self, data: dict, merge: bool = False) -> None:
        """Mimics a Firestore `DocumentReference.set()`. Used by the
        posts/{tokenId} provenance-stamping path (`migration_lib.
        post_provenance`) -- the one write this test suite's fakes support,
        alongside the otherwise read-only Firestore access everything else
        here uses."""
        if merge and self._docs.get(self._doc_id) is not None:
            merged = dict(self._docs[self._doc_id])
            merged.update(data)
            self._docs[self._doc_id] = merged
        else:
            self._docs[self._doc_id] = dict(data)


class FakeCollection:
    def __init__(self, docs: dict):
        self._docs = docs

    def stream(self) -> list[FakeDocSnapshot]:
        return [FakeDocSnapshot(doc_id, data) for doc_id, data in self._docs.items()]

    def document(self, doc_id: str) -> FakeDocRef:
        return FakeDocRef(self._docs, doc_id)


class FakeFirestore:
    """Stand-in for a `google.cloud.firestore.Client`. Read-only in every
    test EXCEPT ones exercising posts/{tokenId} provenance stamping
    (`migration_lib.post_provenance`) -- the migration driver's one
    deliberate write path; see `FakeDocRef.set`."""

    def __init__(self, collections: dict[str, dict] | None = None):
        self._collections = collections or {}

    def collection(self, name: str) -> FakeCollection:
        return FakeCollection(self._collections.setdefault(name, {}))


@pytest.fixture
def fake_firestore() -> FakeFirestore:
    return FakeFirestore()
