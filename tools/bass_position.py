"""Experimental stereo cues. Only use --reference with a sample-synchronized,
dry, mono bass track from the same take, with known zero timing offset."""
import argparse
import json

import numpy as np
from scipy.signal import find_peaks

import bass_depth as b


def arrival(channel, dry):
    """First prominent positive peak of normalized cross spectrum, per half.

    A consistency check, not proof of direct sound. Polarity must match.
    """
    size = 8192
    n = min(len(channel), len(dry)) // size
    if n < 16:
        return None
    window = np.hanning(size)
    freq = np.fft.rfftfreq(size, 1 / b.SR)
    estimates = []
    for blocks in np.array_split(np.arange(n), 2):
        cross = np.zeros(len(freq), complex)
        xx = np.zeros(len(freq))
        yy = np.zeros(len(freq))
        dry_power = np.zeros(len(freq))
        # Downweight time-frequency cells dominated by the orchestra.
        # Estimate a per-bin floor over the same half, in bounded memory.
        floor = np.zeros(len(freq))
        for start in range(0, len(blocks), 64):
            idx = blocks[start:start+64, None] * size + np.arange(size)
            floor += (abs(np.fft.rfft(channel[idx] * window))**2).sum(0)
        floor *= .01 / len(blocks)
        for start in range(0, len(blocks), 64):
            idx = blocks[start:start+64, None] * size + np.arange(size)
            x = np.fft.rfft(dry[idx] * window)
            y = np.fft.rfft(channel[idx] * window)
            dry_power += (abs(x)**2).sum(0)
            scale = np.sqrt(abs(y)**2 + floor + b.EPS)
            x /= scale
            y /= scale
            cross += (x.conj() * y).sum(0)
            xx += (abs(x)**2).sum(0)
            yy += (abs(y)**2).sum(0)
        valid = ((freq >= 150) & (freq <= 6000) &
                 (dry_power > dry_power.max()*1e-8) & (floor > floor.max()*1e-8))
        if valid.sum() < 500:
            return None
        spectrum = np.zeros_like(cross)
        spectrum[valid] = cross[valid] / np.sqrt(xx[valid]*yy[valid])
        response = np.fft.irfft(spectrum)
        search = response[:b.SR//10]
        noise = np.std(response[size//4:3*size//4])
        peaks = find_peaks(search, height=max(8*noise, .45*search.max()))[0]
        if not len(peaks):
            return None
        estimates.append(int(peaks[0]))
    return float(np.mean(estimates)) / b.SR if abs(estimates[0]-estimates[1]) <= 2 else None


def stereo_cues(pair):
    """Probe odd partials to suppress a part doubling at the octave."""
    mono = pair.mean(axis=0)
    n = 1 + (len(mono) - b.NFFT) // b.HOP
    if n < 20 or not all(np.any(ch) for ch in pair):
        return {'frames': 0}
    opts = b.build_parser().parse_args([])
    f, dom, peaks, energy = b.bass_salience(mono, n, opts.fmin, opts.fmax)
    gate = energy > np.percentile(energy, 99) * 10**(-opts.gate_db/10)
    masks, _, _ = b.classify_contexts(mono, f, dom, peaks, energy, gate, opts)
    frames = np.flatnonzero(masks['solo'] | masks['with-sections'] | masks['tutti'])
    out = {'frames': len(frames)}
    if len(frames) < 20:
        return out
    df = b.SR / b.NFFT
    baseline = b.context_cues(*pair, f, frames, df, None)
    out.update({k: baseline[k] for k in ('balance_db', 'balance_fund_db')})
    bins = np.arange(int(700/df)+1)
    cross = np.zeros(len(bins), complex)
    levels = []
    fund_levels = []
    fund_phase = []
    for start in range(0, len(frames), 256):
        fi = frames[start:start+256]
        left, right = (b.spectra(ch, fi)[:, bins] for ch in pair)
        h = np.rint(bins * df / f[fi, None])
        odd = (h % 2 == 1) & (abs(bins - h*f[fi, None]/df) <= 1)
        l, r = abs(left)**2, abs(right)**2
        fundamental = odd & (h == 1)
        fl, fr = ((power*fundamental).sum(1) for power in (l, r))
        fund_levels.extend(10*np.log10((fr+b.EPS)/(fl+b.EPS)))
        fund_phase.extend(np.angle((left.conj()*right*fundamental).sum(1)))
        # Give each frame equal weight and compress strong partials.
        weight = odd / np.sqrt(l + r + b.EPS)
        weight /= ((l+r)*weight).sum(1, keepdims=True) + b.EPS
        ll, rr = (weight*l).sum(1), (weight*r).sum(1)
        levels.extend(10*np.log10((rr+b.EPS)/(ll+b.EPS)))
        cross += (2 * left.conj()*right*weight).sum(0)
    lag = np.arange(-32, 33) / b.SR
    curve = (np.exp(2j*np.pi*np.outer(lag, bins*df)) @ cross).real / len(frames)
    out.update(median_fund_db=float(np.median(fund_levels)),
               fund_phase_rad=float(np.median(fund_phase)),
               odd_db=float(np.median(levels)), lag_ms=float(lag[curve.argmax()]*1000),
               concentration=float(curve.max()))
    return out


def measure(pair, dry=None):
    out = stereo_cues(pair)
    if dry is not None:
        times = [arrival(ch, dry) for ch in pair]
        out['arrival_ms'] = [None if t is None else 1000*t for t in times]
        out['mean_path_m'] = (float(np.mean(times))*b.C_SOUND
                              if None not in times and abs(times[0]-times[1]) <= .002 else None)
    return out


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('audio')
    parser.add_argument('--reference')
    args = parser.parse_args()
    dry = b.load_audio(args.reference).mean(axis=0) if args.reference else None
    print(json.dumps(measure(b.load_audio(args.audio), dry), indent=2, allow_nan=False))
