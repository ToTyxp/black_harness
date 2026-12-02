"""Post-hoc stewardship black box: dead-code ratchet, active subtraction patrol, doc archival, and anomaly digest."""

from .store import (
    CLOSED,
    PatrolStore,
    PatrolStoreError,
    StewardWorkspace,
    TRIAGED,
    VERIFIED_DRAFT,
    repo_hash_for_path,
    stable_fingerprint,
)

__all__ = [
    "CLOSED",
    "PatrolStore",
    "PatrolStoreError",
    "StewardWorkspace",
    "TRIAGED",
    "VERIFIED_DRAFT",
    "repo_hash_for_path",
    "stable_fingerprint",
]
