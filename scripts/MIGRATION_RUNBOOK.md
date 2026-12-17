# V1 -> V2 Contract Migration Runbook

This is the operator runbook for `scripts/migrate_contracts_v2.py`, which
replays V1 on-chain state (AuthenSnap NFTs, Token/Glas virtual balances)
onto freshly deployed V2 contracts. Read this fully before running
`--execute` against anything, and read
`authensnap_sc/docs/MIGRATION-V2.md` + `token_sc/docs/MIGRATION-V2.md`
alongside it -- those are the authoritative contract-level specs; this
runbook is the operator checklist built on top of them.

**The script defaults to a plan-only dry run.** It never sends a
transaction unless you pass `--execute`. Treat `--execute` with the same
care you'd treat any mainnet deployment, even for a Sepolia rehearsal.

## 0. Prerequisite: V2 ABIs

The V2 ABIs this script drives live at `scripts/abis_v2/` (`AuthenSnap.json`,
`Token.json`, `Glas.json`) -- a SEPARATE copy from the server's live root
ABI files (`authensnap_server/AuthenSnap.json`/`Token.json`/`Glas.json`),
which stay pointed at V1 until the actual cutover (step 5 below). If you
change the V2 contracts after this runbook was written, recompile
(`npx hardhat compile` in `authensnap_sc`/`token_sc`) and re-copy the three
artifact JSONs into `scripts/abis_v2/` before re-running anything.

## 1. Deploy fresh V2 contracts

This script does not deploy anything -- it only replays state onto
contracts that already exist. Deploy using each contract repo's own
tooling:

- **AuthenSnap V2** (`authensnap_sc/`): `npx hardhat run scripts/deploy.js
  --network <network>`. See `authensnap_sc/docs/MIGRATION-V2.md` sections 1-2
  for the full deploy + Etherscan-verify steps.
- **Token V2** (`token_sc/`): `npx hardhat run scripts/deploy.js --network
  <network>`.
- **Glas V2** (`token_sc/`): `npx hardhat run scripts/deployGlas.js --network
  <network>`. Record the deployed price you pass at construction time --
  this script carries over the V1 price via `setPrice` during execution
  regardless, so the constructor value doesn't need to match, but note it
  for your own records.

Record all three new addresses. These become `--target-nft`,
`--target-token`, `--target-glas` below. **Do not** update the server's
`CONTRACT_ADDRESS`/`TOKEN_CONTRACT_ADDRESS`/`GLAS_CONTRACT_ADDRESS` yet --
that's a later, separate step (section 5).

## 2. Dry run: plan and review

Run the script with no `--execute` flag. This is always safe -- it reads
V1 on-chain state (NFTs via `ownerOf`/`tokenURI`/`getVirtualOwner`,
platform balance, Glas price/pool), reads Firestore's `tokenBalances`
collection, estimates gas against a live `eth_gasPrice` quote from the
target RPC, and writes a plan file. It sends nothing and writes nothing to
Firestore or any contract.

```bash
source venv/bin/activate
python scripts/migrate_contracts_v2.py \
    --target-rpc <TARGET_RPC_URL> \
    --target-nft <NEW_AUTHENSNAP_V2_ADDRESS> \
    --target-token <NEW_TOKEN_V2_ADDRESS> \
    --target-glas <NEW_GLAS_V2_ADDRESS>
```

(Source-side flags default to `SEPOLIA_RPC_URL`/`CONTRACT_ADDRESS`/
`TOKEN_CONTRACT_ADDRESS`/`GLAS_CONTRACT_ADDRESS` from `.env` -- override
with `--source-rpc`/`--source-nft`/`--source-token`/`--source-glas` if
you're migrating from somewhere else.)

Review the printed summary carefully:

- NFT counts (virtual vs. address) and batch counts at the 40-entry cap.
- TKN/GLAS entry counts, totals, and batch counts at the 500-entry cap.
- The carried-over V1 Glas price and pool balance.
- The estimated gas/ETH cost at the target chain's CURRENT gas price, and
  whether the target signer's balance is flagged sufficient.

The plan is also written to `scripts/migration_plan.json` (next to the
checkpoint file) for your own records / a second pair of eyes to review
before anyone runs `--execute`.

If `--balances-from chain` is used, TKN amounts come from the V1 Token
contract's `getVirtualBalance` instead of Firestore's `earnedBalance` --
treat this as a verification/fallback cross-check for the same users
Firestore already found, not a different enumeration source. **GLAS
entries always come from the V1 Glas contract on-chain**, regardless of
this flag -- GLAS has no Firestore mirror (see
`token_sc/docs/MIGRATION-V2.md`, "Migrating existing on-chain virtual
balances").

## 3. Rehearse same-chain BEFORE touching mainnet

Before any mainnet cutover, run a full Sepolia V1 -> Sepolia V2 rehearsal:
deploy fresh V2 contracts to Sepolia (step 1, `--network sepolia`), then run
this script with `--target-rpc` pointed at the SAME Sepolia RPC the source
reads from, `--execute`:

```bash
python scripts/migrate_contracts_v2.py \
    --target-rpc $SEPOLIA_RPC_URL \
    --target-nft <REHEARSAL_V2_ADDRESS> \
    --target-token <REHEARSAL_V2_ADDRESS> \
    --target-glas <REHEARSAL_V2_ADDRESS> \
    --checkpoint scripts/migration_checkpoint.rehearsal.json \
    --execute
```

Use a separate `--checkpoint` path for the rehearsal so it can never be
confused with (or accidentally skip batches from) a later real cutover run.
Sepolia gas is effectively free -- there is no reason to skip this step.

If the script halts partway through (crash, revert, network hiccup), just
re-run the exact same command. It reads the checkpoint file and skips every
batch already confirmed on-chain; see "Checkpointing and resuming" below
for what each halt message means.

## 4. Verification

Phase 3 (verification) runs automatically after a real `--execute`
completes. To re-run it standalone later (e.g. the day after a migration,
or after a `--close-migration` run), use `--verify-only` with the SAME
`--checkpoint` path used during execution (it reads the sibling
`migration_plan.json` the execute run wrote):

```bash
python scripts/migrate_contracts_v2.py \
    --target-rpc <TARGET_RPC_URL> \
    --target-nft <V2_ADDRESS> --target-token <V2_ADDRESS> --target-glas <V2_ADDRESS> \
    --checkpoint scripts/migration_checkpoint.json \
    --verify-only
```

It checks: V2 `totalSupply()` matches the plan's NFT count; a deterministic
spot-check sample of migrated tokens' owner/virtualOwner/tokenURI; TKN/GLAS
`totalVirtualBalance()` match the plan's totals; the Glas solvency
invariant (`getPoolBalance() >= totalVirtualBalance()`); the carried-over
Glas price; and (new, see "Firestore posts/{tokenId} provenance" below) a
spot-check that the same sampled migrated tokens' `posts/{tokenId}` docs
carry the correct provenance fields. Exits nonzero on any failure -- do not
proceed to cutover (or to `--close-migration`, if you haven't run it yet)
until this passes clean.

`--verify-only` needs `FIREBASE_SERVICE_ACCOUNT_JSON` set (same as a normal
`--execute` run) to run the posts-provenance spot-check; if it's unset, that
one check is skipped (with a printed note) rather than failing the whole
verify run -- every other check here is purely on-chain and runs either way.

### Firestore `posts/{tokenId}` provenance

Every confirmed AuthenSnap NFT migration batch (virtual AND address kind)
also merge-sets provenance onto the corresponding `posts/{tokenId}` Firestore
docs, at the same checkpoint granularity as the on-chain batch itself (so a
resumed run never re-stamps a batch that was already stamped):

- `contractAddress` -- the target V2 AuthenSnap address (checksummed).
- `chainId` -- the target chain id.
- `legacy` -- `True`.
- `legacyContract` -- the source V1 AuthenSnap address (checksummed).
- `legacyChainId` -- the source chain id.

**The mobile client reads these fields for the Legacy badge + explorer
links.** A post with no `contractAddress` field (i.e. never migrated, and
predating this feature) falls back to the app's hardcoded legacy default --
so this write is best-effort, not safety-critical: a tokenId with no
existing `posts/{tokenId}` doc (an "address"-kind / externally-held V1
token that was never saved as an app post) is skipped silently and tallied
in the execute-phase log output, not treated as an error. This write is
subject to the same `--execute` gate as every other write this script makes
-- a dry run never touches Firestore posts either.

## 5. Closing migration

`--close-migration` is a SEPARATE, explicit flag -- it is never implied by
`--execute` and does nothing unless combined with it. Only run this once
you've verified the migration is fully complete and correct (step 4
passed):

```bash
python scripts/migrate_contracts_v2.py \
    --target-rpc <TARGET_RPC_URL> \
    --target-nft <V2_ADDRESS> --target-token <V2_ADDRESS> --target-glas <V2_ADDRESS> \
    --checkpoint scripts/migration_checkpoint.json \
    --execute --close-migration
```

This permanently disables every `migrateMint*`/`migrateBatchCredit`
function on all three target contracts (each contract's
`migrationOpen()` getter is read first -- the script proactively skips a
contract if it's already closed, never relying on a revert). All regular
operations (`mintToVirtual`, `creditFromPool`, `exportTokens`, etc.) are
completely unaffected.

## 6. Mainnet cutover (only after step 3's rehearsal has passed clean)

1. Obtain a dedicated mainnet signing key (new `PRIVATE_KEY`-equivalent env
   var, e.g. `MAINNET_PRIVATE_KEY`) and a mainnet RPC URL. Never reuse the
   Sepolia testnet key for mainnet. Fund the signer with enough ETH to cover
   the dry-run's cost estimate PLUS margin for base-fee volatility.
2. Deploy fresh V2 contracts to mainnet (step 1 above, `--network mainnet`
   once that network block exists in `authensnap_sc`/`token_sc`'s
   `hardhat.config.ts`).
3. Run the dry run (step 2) with `--target-rpc` pointed at mainnet, and
   **re-check the printed gas estimate immediately before running
   `--execute`** -- both `authensnap_sc/docs/MIGRATION-V2.md` and
   `token_sc/docs/MIGRATION-V2.md` stress that the benchmarked gas numbers
   are planning estimates, not a live quote; re-estimating right before the
   real run is the only way to catch a base-fee spike.
4. Run `--execute --target-key MAINNET_PRIVATE_KEY_ENV_VAR_NAME`. Since
   target chainId == 1, the script additionally REQUIRES
   `--i-understand-mainnet-costs` or it refuses to proceed and prints the
   estimated ETH cost instead. Pass both flags once you've reviewed the
   estimate and the signer's funded balance.
5. Run verification (step 4). Do not proceed until it passes.
6. Run `--close-migration` (step 5) on the mainnet contracts.

### A note on mainnet cost reality

For the ~496-token AuthenSnap migration specifically,
`authensnap_sc/docs/MIGRATION-V2.md` measured (local Hardhat, same compiled
bytecode) ~210,638 gas/token via `migrateMintToVirtualBatch` at the 40-entry
batch cap, i.e. roughly **104.5M gas total** assuming (per that doc) the
overwhelming majority of V1 tokens are in virtual custody:

- 10 gwei: ~1.045 ETH
- 20 gwei: ~2.090 ETH
- 30 gwei: ~3.134 ETH

This supersedes the older, non-batched estimate in
`/Users/isaaclam/code/jon_projects/GAS_ABUSE_AUDIT-2026-11-25.md` (496
individual `mintToVirtual` calls, ~639.1M gas total, ~1.278 ETH @ 2 gwei /
~25.56 ETH @ a 40 gwei base-fee spike) -- that number predates the batched,
explicit-tokenId migration functions this script actually drives, which are
~83% less total gas and ~97% fewer transactions for the same migration.

TKN/GLAS credit-batch migration is comparatively cheap: `migrateBatchCredit`
converges to roughly **25,100-25,200 gas/user** at the 500-entry batch cap
per `token_sc/docs/MIGRATION-V2.md` -- a few hundred users' worth of balance
migration is on the order of single-digit millions of gas, not the dominant
cost of a cutover.

By contrast, a Sepolia -> Sepolia rehearsal (step 3) is effectively free --
there is no reason to skip it before ever touching mainnet.

## 7. What this script deliberately does NOT do (manual steps)

These are NOT automated by `migrate_contracts_v2.py` -- they must be done
by hand, deliberately, after verification has passed:

1. **Copying the V2 ABIs over the server's live root ABI files.** The
   server loads `AuthenSnap.json`/`Token.json`/`Glas.json` from its own repo
   root at import time. This script reads those files READ-ONLY as the V1
   ABI source during planning/execution/verification -- it never writes to
   them. Once you're ready to cut traffic over, copy the V2 artifacts
   yourselves:
   ```bash
   cp authensnap_sc/artifacts/contracts/AuthenSnap.sol/AuthenSnap.json authensnap_server/AuthenSnap.json
   cp token_sc/artifacts/contracts/Token.sol/Token.json authensnap_server/Token.json
   cp token_sc/artifacts/contracts/Glas.sol/Glas.json authensnap_server/Glas.json
   ```
2. **Updating `CONTRACT_ADDRESS` / `TOKEN_CONTRACT_ADDRESS` /
   `GLAS_CONTRACT_ADDRESS`** (and the RPC URL / signing key, for a mainnet
   cutover) in `authensnap_server/.env` and in the Cloud Run service's env
   config, then redeploying/restarting the server so it picks up the new
   addresses and ABIs.
3. **Fixing the hardcoded V1 contract address** at
   `glass_mobile/components/PostItem.tsx:659` (builds a
   `https://sepolia.etherscan.io/nft/<address>/<tokenId>` explorer URL
   against the OLD V1 address) -- needs the new V2 address, ideally sourced
   from a config constant instead of hardcoded again.
4. **Updating workspace docs to point at the V2 address(es)** -- i.e.
   update CLAUDE.md / integration docs across the three repos. No
   "change coupling" convention doc was found in this workspace at the
   time this runbook was written (searched both
   `/Users/isaaclam/code/jon_projects/` and `/Users/isaaclam/.claude/` for
   the phrase); this list is instead carried over from the file/line
   inventory `authensnap_sc/docs/MIGRATION-V2.md` section 5 already
   compiled for the earlier V2 prep work, which at minimum means:
   - `/Users/isaaclam/code/jon_projects/CLAUDE.md`'s "Key Facts" contract
     address.
   - `.claude/skills/authensnap-integration-specialist.md`'s contract
     address reference.
   - `authensnap_sc/CLAUDE.md`'s "Deployed contract" line (and its
     ownership-model note, now `Ownable2Step`).
   (`authensnap_sc/docs/MIGRATION-V2.md` section 5 already enumerates these
   same three files as go-live TODOs from the earlier V2 prep work -- this
   is the same list, now actually actionable once a V2 address exists.)
5. **Running `--close-migration`** (section 5 above) -- an explicit,
   separate script invocation, not automatic.
6. **Routing production traffic to V2.** Only after all of the above are
   done and verification (section 4) has passed should the Cloud Run
   service actually be serving V2 addresses to real users.

## Checkpointing and resuming

The checkpoint file (`--checkpoint`, default
`scripts/migration_checkpoint.json`) is the single source of truth for
"has this batch already landed on-chain." It is written to disk after
EVERY confirmed transaction, not just at phase boundaries.

If the script halts with a `MigrationSafetyError` ("HALTED: ..."), it is
telling you one of:

- **A batch reverted.** Something is wrong on-chain (e.g. a duplicate
  tokenId, or the pool wasn't funded enough for a Glas credit batch) --
  inspect the transaction on a block explorer before doing anything else.
- **A credit batch was refused before sending** because a sampled user in
  that batch already has a nonzero V2 balance. This usually means the
  checkpoint and the regenerated plan have drifted (e.g. the script was run
  with different `--balances-from` settings across two partial runs), or
  something else already credited that user on V2. Inspect on-chain state
  and the checkpoint file by hand -- the script will not guess for you.
- **A checkpoint entry is "pending" with no resolvable receipt** -- the
  prior run crashed between sending and confirming a transaction, and the
  script can't find a receipt for it (still pending, dropped, or replaced).
  Look the transaction hash up on a block explorer yourself and decide how
  to proceed; the script will never auto-resend or auto-cancel.

Once you've resolved whatever caused the halt, simply re-run the exact
same command -- every already-confirmed batch is skipped automatically.
