"""Conservative order-based draw hints within a validated unified capture."""
from __future__ import annotations

from collections import Counter
from itertools import accumulate

from perfcattle.unity.frame_analysis import DRAW_TYPES


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _positive(value):
    return type(value) is int and value > 0


def _signature(details, *, plain_mesh=False):
    count = details.get('index_count')
    instances = details.get('instance_count')
    # Unity commonly reports zero for an ordinary, non-instanced Mesh.
    if plain_mesh and type(instances) is int and instances == 0:
        instances = 1
    if _positive(count) and _positive(instances):
        return count, instances
    return None


def _draws(events, *, unity):
    # Retain invalid draws as barriers. Even an unnamed/batched draw with the
    # same signature must count against uniqueness, never become an anchor.
    for position, event in enumerate(events):
        event = _mapping(event)
        if unity:
            kind = event.get('type_name')
            if isinstance(kind, str) and kind not in DRAW_TYPES and event.get('kind') != 'draw':
                continue
            detail = _mapping(event.get('detail'))
            signature = _signature(detail, plain_mesh=kind == 'Mesh')
            name = _mapping(detail.get('mesh')).get('name')
            name = name.strip() if isinstance(name, str) else ''
            eligible = (
                kind in ('Mesh', 'InstancedMesh') and name
                and name.lower() not in ('<notavailable>', '(unnamed)', 'unknown')
                and detail.get('draw_call_count') == 1
                and detail.get('frame_event_index', event.get('index')) == event.get('index')
            )
        else:
            if event.get('kind') != 'draw':
                continue
            detail = _mapping(event.get('details'))
            signature = _signature(detail)
            name = event.get('name')
            eligible = (
                (detail.get('indexed') is True or detail.get('kind') == 'draw_indexed')
                and detail.get('indexed') is not False
                and detail.get('draw_count', 1) == 1
                and 'multi' not in str(name).lower()
                and 'multi' not in str(detail.get('draw_kind')).lower()
            )
        yield position, signature, bool(eligible and signature), name


def match_draws(unity_events, gpu_events, *, exact):
    """Return only unique, non-crossing runs of adjacent indexed draws."""
    unity = list(_draws(unity_events, unity=True))
    gpu = list(_draws(gpu_events, unity=False))
    u_counts = Counter(row[1] for row in unity)
    g_counts = Counter(row[1] for row in gpu)
    targets = {sig: j for j, (_, sig, valid, _) in enumerate(gpu)
               if valid and g_counts[sig] == 1}
    pairs = [(i, targets[sig]) for i, (_, sig, valid, _) in enumerate(unity)
             if valid and u_counts[sig] == 1 and sig in targets]

    # Reject both endpoints of any inversion instead of picking an arbitrary
    # longest subsequence. Prefix/suffix extrema keep this linear in draw count.
    lower = accumulate((j for _, j in pairs), max)
    upper = list(accumulate((j for _, j in reversed(pairs)), min))
    ordered = [pair for pair, lo, hi in zip(pairs, lower, reversed(upper)) if lo == hi]
    matches = []
    start = 0
    for end, (i, j) in enumerate(ordered, 1):
        if end < len(ordered) and ordered[end] == (i + 1, j + 1):
            continue
        length = end - start
        if length >= (2 if exact else 3):
            for u, g in ordered[start:end]:
                position, (count, instances), _, name = unity[u]
                matches.append({
                    'unity_index': position, 'gpu_index': gpu[g][0], 'mesh_name': name,
                    'confidence': 'high' if exact and length >= 3 else 'medium',
                    'evidence': [
                        'index_count={}'.format(count),
                        'instance_count={} (normalized)'.format(instances),
                        'unique signature on both sides',
                        '{} consecutive draws in the same order'.format(length),
                        'strict single step' if exact else 'same trigger window; frame unverified',
                    ],
                })
        start = end
    return matches
