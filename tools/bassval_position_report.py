"""Summarize a complete paired position grid from JSON lines on stdin."""
import itertools
import json
import sys
from collections import defaultdict

import numpy as np
from scipy.stats import spearmanr

from bassval import scenes

PIECES = {'beethoven': 21, 'bruckner': 46, 'mahler': 39}
ARRAYS = ('AB', 'ORTF', 'XY')
RADII = (8, 10, 12, 14)
SEATS = ('left', 'centre', 'right')


def grid(rows):
    groups = defaultdict(dict)
    sources = {}
    identity = None
    for row in rows:
        scene, target = row['scene'], row['target']
        key = scene['piece'], scene['setup'], scene['seed']
        piece, setup, seed = key
        if scene != scenes.Scene(piece, setup=setup, seed=seed).as_dict() or target in groups[key]:
            raise ValueError('Unexpected scene or duplicate target')
        provenance = row['provenance']
        code = provenance['algorithm'], provenance['scripts']
        if identity is not None and code != identity:
            raise ValueError('Mixed algorithms')
        identity = code
        files = provenance['sources']
        if len(files) != PIECES[piece] or sources.setdefault(piece, files) != files:
            raise ValueError('Incomplete or inconsistent sources')
        if target in RADII and not np.isclose(target, row['truth']['bass_distance_m']):
            raise ValueError('Incorrect radius')
        groups[key][target] = row
    if set(groups) != set(itertools.product(PIECES, ARRAYS, (1, 2, 3))) or any(
            set(g) != {*SEATS, *RADII, 'absent'} for g in groups.values()):
        raise ValueError('Incomplete position grid')
    return groups


def summarize(groups):
    absent = [g['absent']['mix'] for g in groups]
    present = [g[t] for g in groups for t in (*SEATS, *RADII)]
    errors = [abs(r['mix']['mean_path_m'] - r['truth']['reference_path_m'])
              for r in present if r['mix']['mean_path_m'] is not None]
    # A positive L minus R arrival time indicates a source to the right.
    # Coincident XY has no geometric time baseline.
    delays = [(t, r['mix']['arrival_ms']) for g in groups for t in ('left', 'right')
              if (r := g[t])['scene']['setup'] != 'XY']
    accepted = [(t, a-b) for t, (a, b) in delays
                if a is not None and b is not None and abs(a-b) <= 2]
    out = {'groups': len(groups), 'absent_with_cues': sum('odd_db' in c for c in absent),
           'absent_with_path': sum(c['mean_path_m'] is not None for c in absent),
           'spaced_endpoints': {'total': len(delays), 'available': len(accepted),
                                'correct': sum(d > 0 if t == 'right' else d < 0 for t, d in accepted)},
           'reference': {'available': len(errors), 'total': len(present),
                         'within_10cm': sum(e <= .1 for e in errors),
                         'max_error_m': max(errors, default=None)}}
    for signal in ('mix', 'isolated'):
        lateral = {}
        for cue in ('balance_db', 'balance_fund_db', 'median_fund_db', 'odd_db',
                    'fund_phase_rad', 'lag_ms'):
            sign = -1 if cue == 'lag_ms' else 1
            values = [[sign*g[t][signal][cue] for t in SEATS] for g in groups
                      if all(g[t][signal].get(cue) is not None for t in SEATS)]
            lateral[cue] = dict(complete=len(values),
                                right_above_left=sum(l < r for l, c, r in values),
                                ordered=sum(l < c < r for l, c, r in values),
                                correct_both_sides=sum(l < 0 < r for l, c, r in values))
        radial = {}
        for cue, sign in [('concentration', -1), ('mean_path_m', 1)]:
            if signal == 'isolated' and cue == 'mean_path_m':
                continue
            values = [[g[t][signal][cue] for t in RADII] for g in groups
                      if all(g[t][signal].get(cue) is not None for t in RADII)]
            rhos = [spearmanr(RADII, v).statistic for v in values if len(set(v)) > 1]
            radial[cue] = dict(complete=len(values), varying=len(rhos),
                               mean_rho=float(np.mean(rhos)) if rhos else None,
                               ordered=sum(int(sign*r > .999) for r in rhos))
        out[signal] = dict(lateral=lateral, radial=radial)
    return out


if __name__ == '__main__':
    data = grid(map(json.loads, sys.stdin))
    report = {'all': summarize(list(data.values()))}
    for name in (*PIECES, *ARRAYS):
        report[name] = summarize([g for (piece, setup, _), g in data.items() if name in (piece, setup)])
    print(json.dumps(report, indent=2, allow_nan=False))
