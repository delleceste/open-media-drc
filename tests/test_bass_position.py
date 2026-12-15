"""Controls for the offline double-bass position experiment."""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import bass_depth as b
import bass_position as position
from bassval import scenes, stems
from bassval_position import controls


class Position(unittest.TestCase):
    def test_bruckner_strings(self):
        for token in ('vl1c', 'vl1h', 'vl2d', 'vlac'):
            self.assertEqual(stems.parse_name(f'bruckner_{token}_6.mp3'), (token[:-1], '6'))
        self.assertIsNone(stems.parse_name('bruckner_vl1x_6.mp3'))

    def test_odd_partials_reject_octave_doubling(self):
        t = np.arange(6*b.SR)/b.SR
        low = sum(np.sin(2*np.pi*50*k*t) for k in range(1, 7))
        high = sum(np.sin(2*np.pi*100*k*t) for k in range(1, 4))
        pair = np.array([low + 2*high, 2*low])
        cues = position.stereo_cues(pair)
        self.assertLess(cues['balance_db'], 0)
        self.assertAlmostEqual(cues['odd_db'], 6.02, delta=.15)
        self.assertAlmostEqual(position.stereo_cues(pair[::-1])['odd_db'], -6.02, delta=.15)

    def test_lag_and_silence(self):
        t = np.arange(5*b.SR)/b.SR
        low = sum(np.sin(2*np.pi*50*k*t) for k in range(1, 14))
        pair = np.array([low, np.roll(low, 12)])
        self.assertAlmostEqual(position.stereo_cues(pair)['lag_ms'], .75, delta=.0625)
        self.assertEqual(position.stereo_cues(pair*0), {'frames': 0})

    def test_reference_requires_repeatable_broadband_arrival(self):
        rng = np.random.default_rng(42)
        dry, other = rng.normal(size=(2, 12*b.SR))
        x = np.roll(dry, 480) + other + .8*np.roll(dry, 640)
        self.assertAlmostEqual(position.arrival(x, dry), .03)
        self.assertIsNone(position.arrival(other, dry))
        self.assertIsNone(position.arrival(x, dry*0))
        x[len(x)//2:] = np.roll(dry, 500)[len(x)//2:]
        self.assertIsNone(position.arrival(x, dry))

    def test_paired_controls(self):
        rng = np.random.default_rng(32)
        parts = {'kb': [rng.normal(size=8000)], 'vc': [rng.normal(size=8000)]}
        absent, *rows = controls(parts, scenes.Scene('sample', rt_mid=.4))
        self.assertEqual(absent[0], 'absent')
        np.testing.assert_allclose(absent[2], rows[0][2]-rows[0][3], atol=1e-12)
        self.assertEqual([r[0] for r in rows], ['right', 'centre', 'left', 8, 10, 12, 14])
        self.assertAlmostEqual(rows[0][1]['bass_distance_m'], rows[2][1]['bass_distance_m'])
        for target, truth, mix, isolated in rows:
            np.testing.assert_allclose(mix-isolated, rows[0][2]-rows[0][3], atol=1e-12)
            if isinstance(target, int):
                self.assertAlmostEqual(truth['bass_distance_m'], target)

    def test_reference_path_and_unknown_offset(self):
        dry = np.random.default_rng(23).normal(size=10*b.SR)
        mix = np.array([np.roll(dry, 480), np.roll(dry, 496)])
        out = position.measure(mix, dry)
        self.assertAlmostEqual(out['mean_path_m'], 488*b.C_SOUND/b.SR)
        # A common edit is indistinguishable from extra propagation.
        later = position.measure(np.roll(mix, 160, axis=1), dry)
        self.assertAlmostEqual(later['mean_path_m'] - out['mean_path_m'], 3.43)
        mix[1] = np.roll(dry, 544)
        self.assertIsNone(position.measure(mix, dry)['mean_path_m'])

    def test_narrowband_reference(self):
        sine = np.sin(2*np.pi*50*np.arange(b.SR*10)/b.SR)
        self.assertIsNone(position.arrival(np.roll(sine, 480), sine))

    def test_report_counts_abstention_and_ties(self):
        import bassval_position_report as report
        with self.assertRaises(ValueError):
            report.grid([])
        group = {}
        for t in (*report.SEATS, *report.RADII, 'absent'):
            group[t] = dict(scene={'setup': 'AB'},
                            mix={'arrival_ms': [None, None], 'mean_path_m': None, 'concentration': .7, 'odd_db': 1},
                            isolated={'concentration': .5})
        result = report.summarize([group])
        self.assertEqual(result['absent_with_cues'], 1)
        self.assertEqual(result['reference']['available'], 0)
        self.assertEqual(result['mix']['lateral']['odd_db']['ordered'], 0)
        self.assertEqual(result['mix']['radial']['concentration']['varying'], 0)
        self.assertEqual(result['mix']['radial']['mean_path_m']['complete'], 0)
