import unittest
from copy import deepcopy

from backend.app.playlist.musical import analyze
from backend.app.playlist.planner import automation, joint_plan, validate_automation
from backend.app.playlist.stems import controls
from backend.app.playlist.techniques import catalog
from tests.test_playlist_musical import song


class TechniqueTests(unittest.TestCase):
    def setUp(self):
        self.tracks = [song(i, [1]*64) for i in range(2)]
        self.edit = dict(a_cue=80.15, b_cue=4.15, bars=8)

    def join(self, technique=None, engine='v2-stems', **kwargs):
        edit = {**self.edit, **kwargs}
        if technique:
            edit['technique'] = technique
        return joint_plan(self.tracks, {'0': edit}, engine=engine)['joins'][0]

    def test_reference_and_progressive_share_cues(self):
        ref = self.join()
        self.assertEqual(ref['technique']['applied'], 'exchange')
        blend = self.join('progressive')
        self.assertEqual(ref['geometry_id'], blend['geometry_id'])
        self.assertNotEqual(ref['id'], blend['id'])
        self.assertNotEqual(ref['automation']['b']['mid'], blend['automation']['b']['mid'])
        self.assertEqual(self.join(bars=16)['technique']['applied'], 'progressive')
        with self.assertRaisesRegex(ValueError, 'eight bars'):
            self.join('progressive', bars=4)

    def test_drums_lead_other_sources(self):
        layered = self.join('percussion')
        layers = controls(layered, 'b')
        self.assertGreater(layers['drums'][0][1], layers['other'][0][1])
        self.assertEqual(layers['bass'][0][1], 0)
        with self.assertRaises(ValueError):
            self.join('percussion', engine='v2')

    def test_vocal_requires_observed_ending_and_clear_backing(self):
        with self.assertRaisesRegex(ValueError, 'Vocal to instrumental'):
            self.join('vocal')
        self.tracks[0]['vocals'] = [
            dict(start=0, end=84, observed=True, prominence=.8),
            dict(start=84, end=129, observed=True, prominence=.01)]
        join = self.join()
        self.assertEqual(join['technique']['applied'], 'vocal')
        self.assertEqual(join['automation']['a']['gain'][1][1], 1)
        self.tracks[1]['vocals'] = [
            dict(start=0, end=6, observed=True, prominence=.5),
            dict(start=6, end=129, observed=True, prominence=.01)]
        with self.assertRaisesRegex(ValueError, 'Vocal to instrumental'):
            self.join('vocal')

    def test_drop_requires_musical_evidence(self):
        with self.assertRaisesRegex(ValueError, 'Breakdown to drop'):
            self.join('breakdown')
        for track, bar, role in zip(self.tracks, [44, 6], ['breakdown', 'drop']):
            track['music'] = analyze(track)
            track['music']['bars'][bar]['role'] = role
        join = self.join('breakdown')
        self.assertEqual(join['phrase']['bar'], 4)
        self.assertEqual(join['automation']['b']['lp'][-1][1], 20000)
        self.assertEqual(controls(join, 'b')['bass'][-2][1], 1)

    def test_harmony_and_automation(self):
        with self.assertRaisesRegex(ValueError, 'Harmonic blend'):
            self.join('harmonic')
        for track in self.tracks:
            track['key'] = 'A minor (estimate)'
            for row in track['features']:
                row['chroma'] = [1]+[0]*11
        self.assertEqual(self.join(bars=16)['technique']['applied'], 'harmonic')
        curves = automation('filter')
        join = self.join('harmonic', automation=deepcopy(curves))
        self.assertEqual(join['automation'], curves)
        self.assertTrue(join['phrase']['custom_deck'])

    def test_solo_endpoints_and_ordering(self):
        for key in ['exchange', 'progressive', 'percussion']:
            join = self.join(key)
            validate_automation(join['automation'])
            for side, edge in [('a', 0), ('b', -1)]:
                self.assertEqual(join['automation'][side]['gain'][edge][1], 1)
                for curve in controls(join, side).values():
                    self.assertEqual(curve[edge][1], 1)
                    self.assertTrue(all(a[0] < b[0] for a, b in zip(curve, curve[1:])))
        self.assertEqual(catalog('classic'), {})
        with self.assertRaises(ValueError):
            self.join('percussion', preset='blend')
