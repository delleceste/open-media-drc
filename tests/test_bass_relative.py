"""Offline controls for pitch, matched note decay and listener blinding."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
from scipy.io import wavfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'tools'))
import bass_relative as probe
import bass_listening as listening
from bass_depth import SR


def plucks(hz=50, decay=5, count=3):
    t = np.arange(SR)/SR
    tone = sum(np.sin(2*np.pi*k*hz*t)/k for k in range(1, 7))
    x = np.r_[np.zeros(SR//2), np.tile(tone*np.exp(-decay*t), count)]
    return np.array([x, 2*x])


class Relative(unittest.TestCase):
    def test_pitch_and_level(self):
        x = plucks()
        f, ok = probe.pitches(x)
        self.assertGreater(ok.sum(), 20)
        self.assertAlmostEqual(float(np.median(f[ok])), 50, delta=1)
        self.assertAlmostEqual(probe.balance(x)['median_fund_db'], 6.02, places=2)
        self.assertAlmostEqual(probe.balance(x[::-1])['median_fund_db'], -6.02, places=2)
        self.assertFalse(probe.pitches(plucks(100))[1].any())
        self.assertFalse(probe.candidates(x*0))
        self.assertEqual(probe.balance(x[:, :100]), {'frames': 0})

    def test_paired_decay_and_section_subtraction(self):
        notes = [probe.Note('bass', i+.5, 50, 'pizzicato') for i in range(3)]
        notes += [probe.Note('strings', i+4, 100, 'pizzicato') for i in range(3)]
        a, b = [np.hstack([plucks(decay=d), plucks(100)]) for d in (4, 7)]
        result = probe.compare(probe.analyse([a, b*.2], notes))
        self.assertEqual(result['bass']['matched_notes'], 3)
        self.assertAlmostEqual(result['strings']['drop_db'], 0, places=5)
        self.assertGreater(result['bass_minus_strings']['drop_db'], 4)
        self.assertAlmostEqual(result['bass_minus_strings']['decay_db_s'], 26, delta=2)
        self.assertAlmostEqual(result['bass']['fundamental_rl_db'], 0, places=5)

    def test_rejections(self):
        x = plucks()
        notes = [probe.Note('bass', t, 50) for t in (0, .5, .6)]
        notes.append(probe.Note('bass', 2, 50, 'bowed'))
        rows = probe.analyse([x, x*0], notes)
        self.assertEqual(rows[0]['measurements'][0]['reason'], 'boundary')
        self.assertEqual(rows[1]['reason'], 'overlap')
        self.assertEqual(rows[3]['reason'], 'bowed')
        self.assertEqual(probe.compare(rows)['bass'], {'matched_notes': 0})
        self.assertIn('reason', probe.measure(plucks(100), notes[1]))
        self.assertEqual(probe.measure(x*0, notes[1])['reason'], 'silence')
        with self.assertRaises(ValueError):
            probe.Note('bass', 1, float('nan'))

    def test_session_summary_uses_one_selection_and_keeps_sparse_tracks(self):
        from unittest.mock import patch
        x = plucks()
        with patch.object(probe, 'pitches', wraps=probe.pitches) as pitches:
            result = probe.track_summary(x)
            pitches.assert_called_once()
        self.assertEqual(result['median_fund_db'], probe.balance(x)['median_fund_db'])
        self.assertEqual(result['attacks'], 3)
        self.assertGreater(result['drop_db'], 0)
        self.assertGreater(result['decay_db_s'], 0)
        self.assertNotIn('drop_db', probe.track_summary(plucks(count=2)))
        self.assertEqual(probe.track_summary(x*0), dict(frames=0, candidates=0, attacks=0))

    def test_demo_download_cache_and_integrity(self):
        import hashlib
        import io
        import zipfile
        from unittest.mock import patch
        import bass_demo

        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('sample_kb_6.mp3', b'bass')
            archive.writestr('sample_kb_1.mp3', b'other mic')
        digest = hashlib.sha256(data.getvalue()).hexdigest()
        data.seek(0)
        with tempfile.TemporaryDirectory() as d, patch.dict(bass_demo.ARCHIVES, sample=digest), \
                patch.object(bass_demo.urllib.request, 'urlopen', return_value=data) as fetch:
            root = Path(d)
            bass_demo.extract('sample', root, root/'first')
            bass_demo.extract('sample', root, root/'cached')
            fetch.assert_called_once()
            self.assertEqual(list((root/'cached').iterdir()), [root/'cached'/'sample_kb_6.mp3'])
            (root/'sample.zip').write_bytes(b'corrupt')
            with self.assertRaises(ValueError):
                bass_demo.extract('sample', root, root/'corrupt')

    def test_blind_pair(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name, gain in [('x', .1), ('y', .3)]:
                wavfile.write(root/(name+'.wav'), SR, (plucks().T*gain).astype('float32'))
            manifest = root/'pairs.csv'
            manifest.write_text('id,first,second\nphrase,x.wav,y.wav\n')
            dest = root/'trial'
            listening.prepare(manifest, dest)
            pub = dest/'listen'
            a, b = [wavfile.read(pub/f'001-{k}.wav')[1] for k in 'AB']
            np.testing.assert_allclose(a, b, atol=1e-6)
            self.assertLessEqual(abs(a).max(), .901)
            with self.assertRaises(ValueError):
                listening.reveal(dest)
            answers = pub/'answers.csv'
            answers.write_text('trial,farther\n001,SAME\n')
            self.assertEqual(listening.reveal(dest), {'phrase': 'same'})
            answers.write_text('trial,farther\n001,B\n')
            key = json.loads((dest/'key.json').read_text())
            self.assertEqual(listening.reveal(dest)['phrase'], key['001']['B'])

    def test_archived_grid_and_missing_control(self):
        import gzip
        import bass_relative_report as report
        folder = Path(__file__).resolve().parents[1]/'doc'/'bass-relative-2026-12-16'
        with gzip.open(folder/'results.jsonl.gz', 'rt') as f:
            rows = list(map(json.loads, f))
        self.assertEqual(report.report(rows), json.loads((folder/'summary.json').read_text()))
        with self.assertRaises(ValueError):
            report.report(rows[:-1])

    def test_manual_onsets_and_mismatched_peak(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'notes.csv'
            path.write_text('section,time,hz,articulation\nbass,0.5,50,pizzicato\n')
            notes = probe.read_notes(path)
        x = plucks()
        row = probe.analyse([x, np.roll(x, int(.112*SR), axis=1)], notes)[0]
        self.assertEqual(row['reason'], 'unmatched attacks')
