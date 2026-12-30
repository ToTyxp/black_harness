"""Shared review evidence helpers for delivery branch snapshot tests."""

from boxes.worktree_occ import _snapshots


def split_reviews(data):
    index = {}
    for row in data["reviews"]:
        entry = {key: row[key] for key in _snapshots._REVIEW_BINDING}
        entry.update({key: row.pop(key) for key in _snapshots._REVIEW_EVIDENCE_FIELDS})
        index[str(row["round"])] = entry
    data["review_evidence"] = index
