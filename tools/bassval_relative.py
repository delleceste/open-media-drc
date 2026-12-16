"""Generate or analyse paired full-excerpt ORTF controls for bass_relative."""
import argparse
import json
from pathlib import Path

import numpy as np

from bassval import render, scenes, stems
from bassval.__main__ import FS, algorithm_identity, file_digest, input_identity

CONDITIONS = {
    'main': {}, 'near': {'bass_shift': 4.}, 'far': {'bass_shift': -2.},
    'short': {'rt_mid': 1.4}, 'long': {'rt_mid': 2.6},
    'aligned': {'spot': 'aligned'}, 'early': {'spot': 'unaligned'},
    'strong': {'spot': 'aligned', 'spot_db': 6.},
}


def generate(folder, out, condition):
    scene = scenes.Scene(folder.name, **CONDITIONS[condition])
    parts = stems.load_piece(str(folder), FS)
    components = {}
    pair, truth = render.render_scene(scene, parts, FS, components)
    out.mkdir(exist_ok=True, parents=True)
    np.save(out / condition, pair)
    if condition == 'main':
        for name, audio in {
            'kb': components['dry_bass'], 'vc': sum(parts['vc']),
            'absent': components['other_main'], 'isolated': components['bass_main'],
            'louder': components['other_main'] + 2 * components['bass_main'],
        }.items():
            np.save(out / name, audio)
    meta = dict(scene=scene.as_dict(), truth=truth,
                inputs=input_identity(str(folder), None, algorithm_identity()))
    (out / (condition + '.json')).write_text(json.dumps(meta))


def accepted(rows):
    return [r for r in rows if 'measurements' in r and
            all('reason' not in m for m in r['measurements'])]


def controls(folder):
    import bass_relative as probe
    import bass_depth as b

    meta = {c: json.loads((folder / (c+'.json')).read_text()) for c in CONDITIONS}
    for c, settings in CONDITIONS.items():
        if (meta[c]['scene'] != scenes.Scene(folder.name, **settings).as_dict()
                or meta[c]['inputs'] != meta['main']['inputs']):
            raise ValueError('Inconsistent control inputs')
    def load(name):
        return np.load(folder / (name+'.npy'), mmap_mode='r')

    notes = []
    for stem, section in [('kb', 'bass'), ('vc', 'strings')]:
        x = load(stem)
        notes.extend(probe.candidates(np.stack([x, x]), section))
    main = load('main')
    auto = {}
    for name in ('main', 'absent', 'isolated'):
        x = load(name)
        rows = probe.analyse([x], probe.candidates(x))
        auto[name] = dict(candidates=len(rows), usable=len(accepted(rows)))

    def legacy(pair):
        mono = pair.mean(0)
        opts = b.build_parser().parse_args([])
        n = 1 + (len(mono)-b.NFFT)//b.HOP
        f, dom, peaks, e = b.bass_salience(mono, n, opts.fmin, opts.pizz_fmax)
        gate = e > np.percentile(e, 99)*10**(-opts.gate_db/10)
        _, onsets, env = b.classify_contexts(mono, f, dom, peaks, e, gate, opts)
        vals = b.pizz_clarity(env, onsets)
        return dict(count=len(vals), median_db=float(np.median(vals)) if vals else None)

    comparisons = {}
    for name in (*CONDITIONS, 'louder', 'absent'):
        x = load(name)
        rows = probe.analyse([main, x], notes)
        comparisons[name] = dict(change=probe.compare(rows), original_clarity=legacy(x))
    return dict(scene_metadata=meta, automatic=auto, dry_candidates={
        s: sum(n.section == s for n in notes) for s in probe.RANGES}, comparisons=comparisons)


def annotations(root, piece):
    """Use labelled pitches for scoring only, never for automatic selection."""
    import bass_relative as probe
    import bass_depth as b
    from bassval_followup import note_hz

    label = root/'annotations'/piece/'doublebass.txt'
    notes = [(float(a), float(z), note_hz(k)) for a, z, k in
             (line.split(',') for line in label.read_text().splitlines() if line.strip())]
    paths = sorted((root/'audio'/piece).glob('*.wav'))
    tracks = {p.stem: stems.decode(str(p), FS) for p in paths}
    size = max(map(len, tracks.values()))
    dry, cello, other = (np.zeros(size) for _ in range(3))
    for name, x in tracks.items():
        dest = dry if name == 'doublebass' else cello if name == 'cello' else other
        dest[:len(x)] += x
    del tracks
    out = {'sources': {p.name: file_digest(p) for p in [label, *paths]}}
    for name, x in [('bass', dry), ('cello', cello), ('both', dry+cello),
                    ('absent', other+cello), ('mix', other+cello+dry)]:
        pair = np.stack([x, x])
        f, selected = probe.pitches(pair)
        t = (np.arange(len(f))*b.HOP + b.NFFT/2)/FS
        eligible, correct = np.zeros((2, len(f)), bool)
        half = b.NFFT/(2*FS)
        for start, end, hz in notes:
            if 29 <= hz <= 63:
                mask = (t >= start+half) & (t < end-half)
                eligible |= mask
                correct |= mask & (abs(12*np.log2(f/hz)) <= .5)
        rows = accepted(probe.analyse([pair], probe.candidates(pair)))
        score = dict(frames=len(t), selected=int(selected.sum()), usable=len(rows))
        if name not in ('absent', 'cello'):
            # Score the existing detector on exactly the same time and pitch mask.
            opts = b.build_parser().parse_args([])
            old, dom, peaks, e = b.bass_salience(x, len(f), opts.fmin, opts.fmax)
            gate = e > np.percentile(e, 99)*10**(-opts.gate_db/10)
            masks, _, _ = b.classify_contexts(x, old, dom, peaks, e, gate, opts)
            present = masks['solo'] | masks['with-sections'] | masks['tutti']
            old_correct = np.zeros(len(f), bool)
            for start, end, hz in notes:
                if 29 <= hz <= 63:
                    old_correct |= ((t >= start+half) & (t < end-half)
                                    & (abs(12*np.log2(old/hz)) <= .5))
            score.update(original_correct=int((present & old_correct).sum()), eligible=int(eligible.sum()), missed=int((eligible & ~selected).sum()),
                         wrong_pitch=int((eligible & selected & ~correct).sum()),
                         correct=int((correct & selected).sum()))
            score['onset_pitch_matches'] = sum(any(
                abs(r['measurements'][0]['peak_s']-start) <= .150 and
                abs(12*np.log2(r['hz']/hz)) <= .5 for start, _, hz in notes) for r in rows)
        out[name] = score
    return out


def seating(folder, setup, seed):
    from itertools import islice
    from bassval_position import controls as positions
    import bass_relative as probe

    scene = scenes.Scene(folder.name, setup=setup, seed=seed)
    parts = stems.load_piece(str(folder), FS)
    rows = {target: probe.balance(mix) for target, _, mix, _ in
            islice(positions(parts, scene), 4)}
    return dict(scene=scene.as_dict(), seats=rows,
                inputs=input_identity(str(folder), None, algorithm_identity()))


if __name__ == '__main__':
    import bass_relative
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['render', 'controls', 'annotations', 'seating'])
    parser.add_argument('piece')
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--stems', type=Path)
    parser.add_argument('--condition', choices=CONDITIONS)
    parser.add_argument('--setup', choices=['AB', 'ORTF', 'XY'], default='ORTF')
    parser.add_argument('--seed', type=int, default=1)
    args = parser.parse_args()
    folder = args.work / args.piece
    if args.action == 'render':
        if not args.stems or not args.condition:
            parser.error('render requires --stems and --condition')
        generate(args.stems / args.piece, folder, args.condition)
    else:
        if args.action == 'seating':
            if not args.stems:
                parser.error('seating requires --stems')
            results = seating(args.stems / args.piece, args.setup, args.seed)
        elif args.action == 'controls':
            results = controls(folder)
        else:
            results = annotations(args.work/'PHENICX-Anechoic', args.piece)
        print(json.dumps(dict(piece=args.piece, action=args.action, results=results,
                              probe=file_digest(bass_relative.__file__), runner=file_digest(__file__)),
                         allow_nan=False))
