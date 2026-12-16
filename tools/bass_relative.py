"""Measure note attacks and decays in one or two time-aligned stereo mixes."""
import argparse
import csv
from dataclasses import asdict, dataclass
import json

import numpy as np
from scipy.ndimage import uniform_filter1d
from scipy.stats import theilslopes

import bass_depth as b

STEP = b.PZ_HOP / b.SR
RANGES = {'bass': (29, 63), 'strings': (65, 200)}


@dataclass(frozen=True)
class Note:
    section: str
    time: float
    hz: float
    articulation: str = 'candidate'

    def __post_init__(self):
        if self.section not in RANGES or self.articulation not in ('candidate', 'pizzicato', 'bowed'):
            raise ValueError('Unknown section or articulation')
        low, high = RANGES[self.section]
        if self.section == 'bass' and self.articulation != 'candidate':
            high = 100
        if not (low <= self.hz <= high and np.isfinite(self.time) and self.time >= 0):
            raise ValueError(f'Invalid onset or pitch for {self.section}')


def read_notes(path):
    with open(path, newline='') as f:
        return [Note(r['section'], float(r['time']), float(r['hz']), r['articulation'])
                for r in csv.DictReader(f)]


def pitches(pair, section='bass'):
    """Require a resolved fundamental and independent odd partial support."""
    n = max(0, 1 + (pair.shape[1] - b.NFFT)//b.HOP)
    low, high = RANGES[section]
    grid = low * 2**(np.arange(0, 12*np.log2(high/low), .1)/12)
    bins = np.rint(grid[:, None] * np.arange(1, 7) * b.NFFT/b.SR).astype(int)
    f, energy, accepted = np.zeros(n), np.zeros(n), np.zeros(n, bool)
    for start in range(0, n, 128):
        idx = np.arange(start, min(start+128, n))
        power = sum(abs(b.spectra(ch, idx))**2 for ch in pair)
        total = power[:, 6:385].sum(1)
        local = np.maximum(0, uniform_filter1d(power, 3, axis=1))
        peaks = local[:, bins]
        floor = (local[:, bins-4] + local[:, bins+4])/2
        contrast = peaks/(floor + total[:, None, None]*1e-5 + b.EPS)
        strong = contrast > 4
        odd = strong[:, :, ::2]
        share = 3*peaks.sum(2)/(total[:, None]+b.EPS)
        good = (odd[:, :, 0] & (odd.sum(2) >= 2) & (strong.sum(2) >= 4)
                & (share >= .10) & (3*peaks[:, :, 0] > total[:, None]*.005))
        score = np.log1p(np.minimum(contrast, 100)).sum(2)*np.sqrt(share)
        best = np.where(good, score, -1).argmax(1)
        f[idx], energy[idx], accepted[idx] = grid[best], total, good.any(1)
    if n:
        accepted &= energy > np.percentile(energy, 99)*1e-4
    return f, accepted


def balance(pair, *, selection=None):
    """Median channel balance on supported fundamentals, independent of attack shape."""
    f, ok = pitches(pair) if selection is None else selection
    frames = np.flatnonzero(ok)
    result = {'frames': len(frames)}
    if len(frames) < 20:
        return result
    levels = []
    for start in range(0, len(frames), 256):
        idx = frames[start:start+256]
        bins = np.rint(f[idx, None]*b.NFFT/b.SR).astype(int) + np.arange(-1, 2)
        left, right = ((abs(np.take_along_axis(b.spectra(ch, idx), bins, axis=1))**2).sum(1)
                       for ch in pair)
        levels.extend(10*np.log10((right+b.EPS)/(left+b.EPS)))
    result['median_fund_db'] = float(np.median(levels))
    return result


def candidates(pair, section='bass', *, selection=None):
    """Propose pitch runs, leaving articulation and instrument unverified."""
    f, ok = pitches(pair, section) if selection is None else selection
    notes = []
    i = 0
    while i < len(f):
        if not ok[i]:
            i += 1
            continue
        j = i+1
        while j < len(f) and ok[j] and abs(12*np.log2(f[j]/f[i])) <= .6:
            j += 1
        if j-i >= 2:
            notes.append(Note(section, (i*b.HOP+b.NFFT/2)/b.SR, float(np.median(f[i:j]))))
        i = j
    return notes


def envelope(pair, note):
    """Fixed-pitch projections on both channels. Time zero is the supplied onset."""
    centres = round(note.time*b.SR) + np.arange(-12, 49)*b.PZ_HOP
    offsets = np.arange(b.PZ_NFFT) - b.PZ_NFFT//2
    if centres[0]+offsets[0] < 0 or centres[-1]+offsets[-1] >= pair.shape[1]:
        return None
    samples = pair[:, centres[:, None]+offsets]
    basis = np.exp(-2j*np.pi*note.hz/b.SR * np.outer(offsets, np.arange(1, 7)))
    return abs((samples*np.hanning(b.PZ_NFFT)) @ basis)**2


def measure(pair, note):
    power = envelope(pair, note)
    if power is None:
        return {'reason': 'boundary'}
    # An octave doubler has no ideal partials on the odd harmonics.
    odd = power[:, :, ::2].sum((0, 2))
    peak = 6 + int(odd[6:22].argmax())
    if odd[peak] <= b.EPS:
        return {'reason': 'silence'}
    db = 10*np.log10(odd/odd[peak]+b.EPS)
    rise = -float(np.median(db[peak-6:peak-3]))
    tail = db[peak:peak+21]
    if rise < 6:
        return {'reason': 'weak attack'}
    if np.max(tail - np.minimum.accumulate(tail)) > 5:
        return {'reason': 'renewed energy'}
    if np.median(tail[-4:]) > -3:
        return {'reason': 'weak decay'}
    # Check the proposed pitch independently in each recording. A strong
    # attack at another instrument's frequency can leak into the short FFT.
    start = round(note.time*b.SR) + (peak-12)*b.PZ_HOP - b.HOP
    window = pair[:, start:start+b.NFFT]
    spectrum = (abs(np.fft.rfft(window*b.WIN))**2).sum(0)
    bins = np.rint(note.hz*np.array([1, 3, 5])*b.NFFT/b.SR).astype(int)
    local = uniform_filter1d(spectrum, 3)
    supported = local[bins] > 2*((local[bins-4]+local[bins+4])/2 + spectrum.sum()*1e-5)
    if not supported[0] or supported.sum() < 2:
        return {'reason': 'pitch unsupported'}
    slope = theilslopes(tail[2:], np.arange(2, 21)*STEP).slope
    left, right = power[:, peak:peak+5, 0].sum(1)
    early = odd[peak:peak+5].mean()
    late = odd[peak+12:peak+21].mean()
    return dict(peak_s=note.time+(peak-12)*STEP, rise_db=rise,
                drop_db=float(10*np.log10(early/(late+b.EPS))),
                decay_db_s=float(-slope),
                fundamental_rl_db=float(10*np.log10((right+b.EPS)/(left+b.EPS))))


def analyse(pairs, notes):
    """Keep note identities fixed. A failed measurement excludes the whole pair."""
    if len(pairs) not in (1, 2):
        raise ValueError('Expected one or two mixes')
    rows = []
    for section in RANGES:
        ordered = sorted((n for n in notes if n.section == section), key=lambda n: n.time)
        for i, note in enumerate(ordered):
            row = asdict(note)
            if note.articulation == 'bowed':
                row['reason'] = 'bowed'
            elif i+1 < len(ordered) and ordered[i+1].time-note.time < .48:
                row['reason'] = 'overlap'
            else:
                measurements = [measure(x, note) for x in pairs]
                if (len(measurements) == 2 and all('peak_s' in m for m in measurements)
                        and abs(measurements[0]['peak_s']-measurements[1]['peak_s']) > .080001):
                    row['reason'] = 'unmatched attacks'
                else:
                    row['measurements'] = measurements
            rows.append(row)
    return rows


def compare(rows):
    """Paired differences in physical cues, never a calibrated listening score."""
    out = {}
    for section in RANGES:
        pairs = [r['measurements'] for r in rows if r['section'] == section
                 and len(r.get('measurements', [])) == 2
                 and all('reason' not in m for m in r['measurements'])]
        result = {'matched_notes': len(pairs)}
        if len(pairs) >= 3:
            for field in ('drop_db', 'decay_db_s', 'fundamental_rl_db'):
                result[field] = float(np.median([y[field]-x[field] for x, y in pairs]))
        out[section] = result
    if min(out[s]['matched_notes'] for s in RANGES) >= 3:
        out['bass_minus_strings'] = {k: out['bass'][k]-out['strings'][k]
                                     for k in ('drop_db', 'decay_db_s')}
    return out


def track_summary(pair):
    """Bounded session payload, sharing one pitch pass across both measurements."""
    selection = pitches(pair)
    result = balance(pair, selection=selection)
    notes = candidates(pair, selection=selection)
    rows = analyse([pair], notes)
    usable = [r['measurements'][0] for r in rows if 'measurements' in r
              and 'reason' not in r['measurements'][0]]
    result.update(candidates=len(notes), attacks=len(usable))
    if len(usable) >= 3:
        for field in ('drop_db', 'decay_db_s'):
            result[field] = float(np.median([m[field] for m in usable]))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('first')
    parser.add_argument('second', nargs='?')
    parser.add_argument('--notes', help='CSV with section,time,hz,articulation')
    args = parser.parse_args()
    pairs = [b.load_audio(path) for path in (args.first, args.second) if path]
    notes = read_notes(args.notes) if args.notes else candidates(pairs[0])
    rows = analyse(pairs, notes)
    result = dict(selection='supplied' if args.notes else 'automatic on first mix',
                  automatic_balance=[balance(x) for x in pairs],
                  notes=rows, perceived_depth='insufficient evidence')
    if args.second:
        result['second_minus_first'] = {
            kind: compare([r for r in rows if r['articulation'] == kind])
            for kind in ('candidate', 'pizzicato') if any(r['articulation'] == kind for r in rows)
        }
    print(json.dumps(result, indent=2, allow_nan=False))
