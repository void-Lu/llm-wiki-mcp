from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

_CONFLICT_MARKER = re.compile(r"^(\[CONFLICT with [^\]]+\])\s*")


def conflict_groups(hits: Sequence[Mapping[str, object]]) -> list[list[int]]:
    """Return connected hit components, keeping every contradiction pair atomic."""
    labels = [{str(hit.get("path") or ""), str(hit.get("page_id") or "")} for hit in hits]
    links = [
        {str(value) for value in values} if isinstance(values, Sequence) and not isinstance(values, (str, bytes)) else set()
        for values in (hit.get("conflicts_with", ()) for hit in hits)
    ]
    groups: list[list[int]] = []
    visited: set[int] = set()
    for start in range(len(hits)):
        if start in visited:
            continue
        pending, members = [start], set()
        while pending:
            current = pending.pop()
            if current in members:
                continue
            members.add(current)
            visited.add(current)
            pending.extend(
                other for other in range(len(hits)) if other not in members
                and (links[current] & labels[other] or links[other] & labels[current])
            )
        groups.append(sorted(members))
    return groups


def conflict_marker_prefix(value: str) -> str:
    match = _CONFLICT_MARKER.match(value)
    return match.group(0) if match else ""
