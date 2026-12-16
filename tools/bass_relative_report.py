"""Summarize the 27 seating, four note-label and three decay experiments."""
import itertools
import json
import sys


def report(rows):
    pieces = ('beethoven', 'bruckner', 'mahler')
    arrays = ('AB', 'ORTF', 'XY')
    seats, notes, controls = {}, {}, {}
    versions = set()
    for row in rows:
        versions.add((row['probe'], row['runner']))
        r, piece = row['results'], row['piece']
        if row['action'] == 'seating':
            scene = r['scene']
            seats[piece, scene['setup'], scene['seed']] = r['seats']
        elif row['action'] == 'annotations':
            notes[piece] = {k: v for k, v in r.items() if k != 'sources'}
        elif row['action'] == 'controls':
            controls[piece] = {k: v for k, v in r.items() if k != 'scene_metadata'}
    if (len(rows) != 34 or len(versions) != 1
            or set(seats) != set(itertools.product(pieces, arrays, (1, 2, 3)))
            or set(notes) != {*pieces, 'mozart'} or set(controls) != set(pieces)):
        raise ValueError('Incomplete, duplicate or mixed-version experiment')

    def stats(groups):
        levels = [[g[t].get('median_fund_db') for t in ('left', 'centre', 'right')]
                  for g in groups]
        full = [v for v in levels if None not in v]
        return dict(groups=len(groups), complete=len(full),
                    endpoints=sum(l < r for l, c, r in full),
                    ordered=sum(l < c < r for l, c, r in full),
                    both_signs=sum(l < 0 < r for l, c, r in full),
                    absent_with_balance=sum('median_fund_db' in g['absent'] for g in groups))

    lateral = {'all': stats(list(seats.values()))}
    for name in (*arrays, *pieces):
        lateral[name] = stats([g for (p, a, _), g in seats.items() if name in (p, a)])
    return dict(seating=lateral, annotations=notes, controls=controls)


if __name__ == '__main__':
    print(json.dumps(report(list(map(json.loads, sys.stdin))), indent=2, sort_keys=True))
