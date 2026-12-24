import unittest
from pathlib import Path
import tempfile

import numpy as np
import soundfile as sf

from backend.app.config import Settings
from backend.app.playlist.stems import controls, remix, prepare, SOURCES, RATE
from backend.app.playlist.planner import joint_plan, automation
from tests.test_playlist import evidence


class StemTests(unittest.TestCase):
    def test_local_residual_is_visible_even_with_low_average(self):
        from backend.app.playlist.stems import residual_report
        dry = np.full((RATE*2,2), .06, dtype='float32')
        layers = np.zeros((4,*dry.shape), dtype='float32')
        layers[0] = dry
        layers[0, RATE:RATE+RATE//2] = 0
        result = residual_report(dry, layers, dict(output_beats=[0,.5,1,1.5,2]))
        self.assertLess(result['residual_rms'], .04)
        self.assertEqual(result['residual_beats'], [2])

    def test_unity_preserves_original_with_imperfect_separation(self):
        random = np.random.default_rng(7)
        dry = random.normal(size=(100, 2)).astype('float32')
        layers = random.normal(size=(4, 100, 2)).astype('float32')
        curves = {name: [[0, 1], [1, 1]] for name in SOURCES}
        np.testing.assert_array_equal(remix(dry, layers, curves), dry)
        curves['bass'] = [[0, 0], [1, 0]]
        np.testing.assert_allclose(remix(dry, layers, curves), dry-layers[1])
        layers[2, 5, 0] = np.nan
        with self.assertRaises(ValueError):
            remix(dry, layers, curves)

    def test_isolated_layer_gains_and_solo_edges(self):
        join = dict(output_beats=list(range(17)), phrase=dict(bar=2), duration=16)
        for side, edge in [('a', 0), ('b', -1)]:
            curves = controls(join, side)
            self.assertTrue(all(points[edge][1] == 1 for points in curves.values()))
            self.assertEqual(set(curves), set(SOURCES))
        incoming = controls(join, 'b')
        self.assertLess(incoming['bass'][0][1], incoming['other'][0][1])
        self.assertGreater(incoming['drums'][0][1], incoming['other'][0][1])

    def test_custom_deck_curves_keep_stem_processing(self):
        tracks = [evidence(i, seconds=32, prominence=.01) for i in range(2)]
        for track in tracks:
            track['vocals'][0]['observed'] = True
        curves = automation('bass-swap')
        edit = dict(a_cue=20.15, b_cue=.15, bars=4, automation=curves)
        plan = joint_plan(tracks, {'0': edit}, engine='v2-stems')
        join = plan['joins'][0]
        self.assertTrue(join['phrase']['custom_deck'])
        self.assertEqual(join['automation'], curves)
        self.assertIn('bar', join['phrase'])

    def test_missing_checkpoint_never_falls_back(self):
        tracks = [evidence(i, seconds=32, prominence=.01) for i in range(2)]
        for e in tracks:
            e['vocals'][0]['observed'] = True
        plan = joint_plan(tracks, {'0': dict(a_cue=20.15, b_cue=.15, bars=4)}, engine='v2-stems')
        with tempfile.TemporaryDirectory() as root:
            work = Path(root)
            paths = [work/'a.wav', work/'b.wav']
            for path, track in zip(paths, plan['tracks']):
                sf.write(path, np.zeros((round(track['duration']*RATE), 2)), RATE, subtype='FLOAT')
            with self.assertRaisesRegex(ValueError, 'HDemucs'):
                prepare(plan, paths, Settings(data_root=work), work, lambda: True)
