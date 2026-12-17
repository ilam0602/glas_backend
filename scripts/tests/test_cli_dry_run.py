"""Tests for the migrate_contracts_v2 CLI entry point -- dry-run safety.

Everything here is faked: no real RPC, no real Firestore, and
`migration_lib.config.load_dotenv` is disabled so the real
`authensnap_server/.env` (and its real PRIVATE_KEY) is never read into the
test process at all.
"""

import migrate_contracts_v2 as cli
from web3 import Web3

from tests.conftest import FakeAccount, FakeContract, FakeEth, FakeFirestore, FakeWeb3

SOURCE_RPC = "http://fake-source-rpc.invalid"
TARGET_RPC = "http://fake-target-rpc.invalid"
TARGET_KEY_ENV = "FAKE_TEST_TARGET_PRIVATE_KEY"

# Valid-shaped (but obviously fake) addresses -- enumerate_v1_nfts()
# checksums its address argument internally, so these must parse as real
# addresses even though nothing ever actually reads them on-chain.
SOURCE_NFT_ADDR = "0x0000000000000000000000000000000000000001"
SOURCE_TOKEN_ADDR = "0x0000000000000000000000000000000000000002"
SOURCE_GLAS_ADDR = "0x0000000000000000000000000000000000000003"
TARGET_NFT_ADDR = "0x0000000000000000000000000000000000000004"
TARGET_TOKEN_ADDR = "0x0000000000000000000000000000000000000005"
TARGET_GLAS_ADDR = "0x0000000000000000000000000000000000000006"


def _patch_everything(monkeypatch):
    """Replaces every live touchpoint `main()` uses with an in-memory fake.

    Returns:
        (contracts_by_address, target_eth) for assertions.
    """
    monkeypatch.setattr("migration_lib.config.load_dotenv", lambda *a, **k: None)

    source_nft = FakeContract(handlers={"totalSupply": {"result": 0}})
    source_token = FakeContract(handlers={"getPlatformBalance": {"result": 0}})
    source_glas = FakeContract(
        handlers={"glasPriceUsd": {"result": 0}, "getPoolBalance": {"result": 0}}
    )
    target_nft = FakeContract()
    target_token = FakeContract()
    target_glas = FakeContract()

    source_w3 = FakeWeb3(FakeEth(chain_id=11155111))
    target_eth = FakeEth(chain_id=11155111)
    target_w3 = FakeWeb3(target_eth)

    fake_account = FakeAccount()
    target_eth.account.from_key = lambda key: fake_account
    target_eth.set_balance(fake_account.address, Web3.to_wei(10, "ether"))

    w3_by_rpc = {SOURCE_RPC: source_w3, TARGET_RPC: target_w3}
    contracts_by_address = {
        SOURCE_NFT_ADDR: source_nft,
        SOURCE_TOKEN_ADDR: source_token,
        SOURCE_GLAS_ADDR: source_glas,
        TARGET_NFT_ADDR: target_nft,
        TARGET_TOKEN_ADDR: target_token,
        TARGET_GLAS_ADDR: target_glas,
    }

    monkeypatch.setattr(cli, "connect", lambda rpc_url: w3_by_rpc[rpc_url])
    monkeypatch.setattr(cli, "get_contract", lambda w3, address, abi: contracts_by_address[address])
    monkeypatch.setattr(cli, "load_v1_abi", lambda key: [])
    monkeypatch.setattr(cli, "load_v2_abi", lambda key: [])
    monkeypatch.setattr(cli, "init_firestore", lambda: FakeFirestore())

    return contracts_by_address, target_eth


def _argv(extra: list[str] | None = None) -> list[str]:
    argv = [
        "--target-rpc", TARGET_RPC,
        "--target-nft", TARGET_NFT_ADDR,
        "--target-token", TARGET_TOKEN_ADDR,
        "--target-glas", TARGET_GLAS_ADDR,
        "--target-key", TARGET_KEY_ENV,
        "--source-rpc", SOURCE_RPC,
        "--source-nft", SOURCE_NFT_ADDR,
        "--source-token", SOURCE_TOKEN_ADDR,
        "--source-glas", SOURCE_GLAS_ADDR,
    ]
    return argv + (extra or [])


def test_dry_run_sends_nothing(monkeypatch, tmp_path):
    contracts, _target_eth = _patch_everything(monkeypatch)
    monkeypatch.setenv(TARGET_KEY_ENV, "0xfakekeyfakekeyfakekeyfakekeyfakekeyfake")
    checkpoint_path = tmp_path / "checkpoint.json"

    exit_code = cli.main(_argv(["--checkpoint", str(checkpoint_path)]))

    assert exit_code == 0
    for contract in contracts.values():
        assert contract.send_log == []
    # Phase 1 always writes the plan file, but --execute was never passed,
    # so no checkpoint should ever have been created.
    assert not checkpoint_path.exists()


def test_dry_run_never_constructs_a_transaction_sender(monkeypatch, tmp_path):
    """Even reachability of the signer-construction code must be excluded
    in a dry run, not just "it happens not to send anything"."""
    _patch_everything(monkeypatch)
    monkeypatch.setenv(TARGET_KEY_ENV, "0xfakekeyfakekeyfakekeyfakekeyfakekeyfake")

    class _ExplodingSender:
        def __init__(self, *a, **k):
            raise AssertionError("TransactionSender must not be constructed in a dry run")

    monkeypatch.setattr(cli, "TransactionSender", _ExplodingSender)
    checkpoint_path = tmp_path / "checkpoint.json"

    exit_code = cli.main(_argv(["--checkpoint", str(checkpoint_path)]))

    assert exit_code == 0


def test_dry_run_never_reaches_the_execute_phase(monkeypatch, tmp_path):
    """`_run_execute_phase` (the function that sends every migration
    transaction) must be literally unreachable without --execute."""
    _patch_everything(monkeypatch)
    monkeypatch.setenv(TARGET_KEY_ENV, "0xfakekeyfakekeyfakekeyfakekeyfakekeyfake")

    def _exploding_execute_phase(*a, **k):
        raise AssertionError("_run_execute_phase must not run without --execute")

    monkeypatch.setattr(cli, "_run_execute_phase", _exploding_execute_phase)
    checkpoint_path = tmp_path / "checkpoint.json"

    exit_code = cli.main(_argv(["--checkpoint", str(checkpoint_path)]))

    assert exit_code == 0


def test_missing_target_key_env_var_is_a_config_error_not_a_crash(monkeypatch, tmp_path, capsys):
    _patch_everything(monkeypatch)
    monkeypatch.delenv(TARGET_KEY_ENV, raising=False)
    checkpoint_path = tmp_path / "checkpoint.json"

    exit_code = cli.main(_argv(["--checkpoint", str(checkpoint_path)]))

    assert exit_code == 2
    assert "Configuration error" in capsys.readouterr().err


def test_dry_run_never_writes_posts_provenance(monkeypatch, tmp_path):
    """A dry run (no --execute) must never reach the posts/{tokenId}
    provenance-stamping write path either -- it's part of Phase 2, which is
    entirely unreachable without --execute (see
    test_dry_run_never_reaches_the_execute_phase)."""
    fake_db = FakeFirestore(collections={"posts": {"1": {"userId": "u1"}}})
    _patch_everything(monkeypatch)
    monkeypatch.setattr(cli, "init_firestore", lambda: fake_db)
    monkeypatch.setenv(TARGET_KEY_ENV, "0xfakekeyfakekeyfakekeyfakekeyfakekeyfake")
    checkpoint_path = tmp_path / "checkpoint.json"

    exit_code = cli.main(_argv(["--checkpoint", str(checkpoint_path)]))

    assert exit_code == 0
    assert fake_db.collection("posts").document("1").get().to_dict() == {"userId": "u1"}


def test_execute_without_mainnet_flag_is_refused_on_chain_id_one(monkeypatch, tmp_path, capsys):
    contracts, target_eth = _patch_everything(monkeypatch)
    target_eth.chain_id = 1  # simulate a mainnet target, still fully faked
    monkeypatch.setenv(TARGET_KEY_ENV, "0xfakekeyfakekeyfakekeyfakekeyfakekeyfake")
    checkpoint_path = tmp_path / "checkpoint.json"

    exit_code = cli.main(_argv(["--checkpoint", str(checkpoint_path), "--execute"]))

    assert exit_code == 2
    assert "mainnet" in capsys.readouterr().err.lower()
    for contract in contracts.values():
        assert contract.send_log == []
    assert not checkpoint_path.exists()
