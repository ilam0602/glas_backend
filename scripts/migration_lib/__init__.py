"""Library code for the V1 -> V2 contract migration driver.

See `scripts/migrate_contracts_v2.py` for the CLI entry point and
`scripts/MIGRATION_RUNBOOK.md` for the operator-facing runbook. Every
module in this package is unit-testable with fakes -- none of them perform
a network call at import time.
"""
