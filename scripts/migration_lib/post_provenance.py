"""Stamps migration provenance onto `posts/{tokenId}` docs.

Writes, unlike `firestore_source.py` (read-only) -- this module uses the
same Firestore client the rest of the driver obtains via
`firestore_source.init_firestore()`, but for a genuinely new write path: the
mobile client reads `contractAddress`/`chainId`/`legacy`/`legacyContract`/
`legacyChainId` off `posts/{tokenId}` for the Legacy badge + explorer links
(see `scripts/MIGRATION_RUNBOOK.md`). Posts without these fields fall back
to the app's hardcoded legacy default.

Only AuthenSnap NFT migration batches reach here -- TKN/GLAS credit batches
have no corresponding post doc, since a `posts/{tokenId}` doc exists per
*token*, not per *user*.
"""

from typing import Any

from web3 import Web3

POSTS_COLLECTION = "posts"


def stamp_batch_provenance(
    firestore_db: Any,
    token_ids: list[int],
    target_contract_address: str,
    target_chain_id: int,
    source_contract_address: str,
    source_chain_id: int,
) -> int:
    """Merge-sets migration provenance onto `posts/{tokenId}` for one
    confirmed NFT migration batch.

    Writes (via `.set(..., merge=True)`, so no other field on the post doc
    is ever touched or clobbered):

        contractAddress = target_contract_address (checksummed)
        chainId         = target_chain_id
        legacy          = True
        legacyContract  = source_contract_address (checksummed)
        legacyChainId   = source_chain_id

    A tokenId with no existing `posts/{tokenId}` doc is skipped silently
    and counted, not treated as an error -- this is the expected case for
    an "address"-kind (externally-held) V1 token that was never saved as
    an app post in the first place.

    Args:
        firestore_db: A WRITE-capable Firestore client (real or fake).
        token_ids: The confirmed batch's tokenIds.
        target_contract_address: The V2 AuthenSnap address these tokens now
            live on.
        target_chain_id: The V2 target chain id.
        source_contract_address: The V1 AuthenSnap address these tokens
            migrated from.
        source_chain_id: The V1 source chain id.

    Returns:
        Count of tokenIds in this batch with no `posts/{tokenId}` doc to
        stamp.
    """
    target_checksum = Web3.to_checksum_address(target_contract_address)
    source_checksum = Web3.to_checksum_address(source_contract_address)

    skipped = 0
    for token_id in token_ids:
        doc_ref = firestore_db.collection(POSTS_COLLECTION).document(str(token_id))
        if not doc_ref.get().exists:
            skipped += 1
            continue
        doc_ref.set(
            {
                "contractAddress": target_checksum,
                "chainId": target_chain_id,
                "legacy": True,
                "legacyContract": source_checksum,
                "legacyChainId": source_chain_id,
            },
            merge=True,
        )
    return skipped
