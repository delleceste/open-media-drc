"""Prepare level-matched blind pairs and decode completed listening responses."""
import argparse
import csv
import json
from pathlib import Path
import secrets

import numpy as np
from scipy.io import wavfile


def read(path):
    rate, x = wavfile.read(path)
    if x.ndim != 2 or x.shape[1] != 2 or not x.size:
        raise ValueError(f'Expected a stereo WAV excerpt: {path}')
    unsigned = x.dtype == np.uint8
    x = x.astype(float)
    if unsigned:
        x -= 128
    rms = np.sqrt(np.mean(x*x))
    if not np.isfinite(rms) or rms <= 0:
        raise ValueError(f'Silent or invalid excerpt: {path}')
    return rate, x/rms


def prepare(manifest, directory):
    with manifest.open(newline='') as f:
        trials = list(csv.DictReader(f))
    if not trials or len({r['id'] for r in trials}) != len(trials):
        raise ValueError('Provide a nonempty manifest with unique trial IDs')
    rng = secrets.SystemRandom()
    rng.shuffle(trials)
    public = directory/'listen'
    directory.mkdir()
    public.mkdir()
    key = {}
    for i, row in enumerate(trials, 1):
        order = ['first', 'second']
        rng.shuffle(order)
        (rate, a), (other, b) = [read(manifest.parent/row[k]) for k in order]
        if rate != other or a.shape != b.shape:
            raise ValueError(f'Unequal sample rates or lengths for {row["id"]}')
        gain = .9/max(abs(a).max(), abs(b).max())
        trial = f'{i:03d}'
        for letter, x in [('A', a), ('B', b)]:
            wavfile.write(public/f'{trial}-{letter}.wav', rate, (gain*x).astype('float32'))
        key[trial] = dict(id=row['id'], A=order[0], B=order[1])
    (directory/'key.json').write_text(json.dumps(key, indent=2))
    with (public/'answers.csv').open('w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['trial', 'farther'])
        writer.writerows((trial, '') for trial in key)


def reveal(directory):
    key = json.loads((directory/'key.json').read_text())
    with (directory/'listen'/'answers.csv').open(newline='') as f:
        rows = list(csv.DictReader(f))
    answers = {r['trial']: r['farther'].strip().upper() for r in rows}
    if (len(rows) != len(key) or answers.keys() != key.keys()
            or not set(answers.values()) <= {'A', 'B', 'SAME'}):
        raise ValueError('Complete every trial exactly once with A, B or SAME')
    return {entry['id']: entry.get(answers[t], 'same') for t, entry in key.items()}


def demo(work, directory):
    """Use 12-second bass-rich passages from the local Aalto controls."""
    import tempfile
    from bass_depth import SR

    with tempfile.TemporaryDirectory(dir=work) as temporary:
        root = Path(temporary)
        manifest = root/'pairs.csv'
        with manifest.open('w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['id', 'first', 'second'])
            for piece in ('beethoven', 'bruckner', 'mahler'):
                def audio(name):
                    return np.load(work/piece/(name+'.npy'), mmap_mode='r')
                length = 12*SR
                bass, rest = audio('isolated'), audio('absent')
                # Choose the passage without using a candidate detector score.
                starts = range(0, bass.shape[1]-length-SR*4+1, SR)
                def energy(x, start):
                    return float(np.mean(x[:, start:start+length]**2))
                floor = float(np.mean(rest**2))*.1
                start = max(starts, key=lambda i: energy(bass, i)/(energy(rest, i)+floor))
                for name in ('near', 'far', 'main', 'strong', 'louder'):
                    samples = audio(name)[:, start:start+length]
                    wavfile.write(root/f'{piece}-{name}.wav', SR, samples.T.astype('float32'))
                for first, second in [('near', 'far'), ('main', 'strong'), ('main', 'louder')]:
                    writer.writerow([f'{piece}-{start//SR}s-{first}-{second}',
                                     f'{piece}-{first}.wav', f'{piece}-{second}.wav'])
        prepare(manifest, directory)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    pack = sub.add_parser('prepare')
    pack.add_argument('manifest', type=Path)
    pack.add_argument('directory', type=Path)
    example = sub.add_parser('demo')
    example.add_argument('work', type=Path)
    example.add_argument('directory', type=Path)
    sub.add_parser('reveal').add_argument('directory', type=Path)
    args = parser.parse_args()
    if args.action == 'prepare':
        prepare(args.manifest, args.directory)
    elif args.action == 'demo':
        demo(args.work, args.directory)
    else:
        print(json.dumps(reveal(args.directory), indent=2))
