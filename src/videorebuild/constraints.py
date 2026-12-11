"""Necessary feasibility checks for bounded physical candidate domains.

This removes impossible pairwise choices; it does not replace the assembler's
global occupied-range history or prove that the surviving domains are feasible.
"""
from __future__ import annotations

from . import _native


def has_distinct_witness_slots(domains):
    """Check whether each group could claim a distinct physical byte slot."""
    anchors = []
    slots = []
    for group, domain in enumerate(domains):
        slots.append([])
        before = len(anchors)
        requires_byte = True
        for parts in domain:
            first = next((part for part in parts if part[2] < part[3]), None)
            if first is None:
                requires_byte = False
                continue
            device, inode, start, end = first
            anchors.append((device, inode, end, start, group))
        if not requires_byte:
            # A witness without a positive extent need not claim a byte.
            return True
        if len(anchors) == before:
            return False

    # All candidates in a slot contain its point. Different slots can still
    # overlap, so finding a matching only permits the exact search to continue.
    anchors.sort()
    physical = point = None
    slot = -1
    for device, inode, end, start, group in anchors:
        if physical != (device, inode) or start > point:
            physical, point = (device, inode), end - 1
            slot += 1
        if not slots[group] or slots[group][-1] != slot:
            slots[group].append(slot)
    if slot + 1 < len(slots):
        return False

    owners = [None] * (slot + 1)
    assigned = [None] * len(slots)
    for root in sorted(range(len(slots)), key=lambda group: len(slots[group])):
        # Find a free slot, allowing previous groups to move along the path.
        pending = [root]
        reached = {}
        free = None
        for group in pending:
            for slot in slots[group]:
                if slot in reached:
                    continue
                reached[slot] = group
                if owners[slot] is None:
                    free = slot
                    break
                pending.append(owners[slot])
            if free is not None:
                break
        if free is None:
            return False
        while free is not None:
            group = reached[free]
            owners[free] = group
            free, assigned[group] = assigned[group], free
    return True


def prune_domains(domains, *, max_edges: int = 200_000, max_checks: int = 800_000):
    """Prune exact physical support in Rust; budget exhaustion retains originals."""
    if max_edges < 0 or max_checks < 0:
        raise ValueError('constraint budgets must be nonnegative')
    original = [list(domain) for domain in domains]
    retained, complete, conflicts, overlaps, supports, removed = _native.prune(
        [[tuple(extents) for _, extents in domain] for domain in original], max_edges, max_checks)
    stats = dict(constraint_complete=complete, constraint_conflicts=conflicts,
                 constraint_overlap_checks=overlaps, constraint_support_checks=supports,
                 constraint_removed=removed)
    return [[domain[index] for index in indexes] for domain, indexes in zip(original, retained)], stats
