"""Git object-tree candidates and optimistic delivery.

Imports point down these layers, with acyclic dependencies within each layer:
4. Public engine and cross-operation coordination.
3. Leases, delegations, merge, review, status and garbage collection.
2. Delivery, rounds, context packing and budgets.
1. Records, lease state, specifications, candidate trees, clones and verification.
0. State I/O, locks, Git plumbing and hook rules.
"""

from ._engine import WorktreeOccEngine

__all__ = ["WorktreeOccEngine"]
