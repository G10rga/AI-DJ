import json
import unittest

from backend.app.playlist.musical import analyze, cycles, rank, vocal_phrases
from backend.app.playlist.planner import joint_plan
from tests.test_playlist import evidence


def song(index, levels):
    track = evidence(index, seconds=len(levels)*2+1, prominence=.01)
    track['vocals'][0]['observed'] = True
    track['features'] = [dict(start=t, end=t+.5, rms=levels[i//4], bass_rms=levels[i//4])
                         for i, t in enumerate(track['beats'][:len(levels)*4])]
    return track


class MusicTests(unittest.TestCase):
    def test_roles_and_duplicate_marker(self):
        track = song(0, [.25]*8+[1]*16+[.25]*8+[.3,.47,.6,.78]+[1]*20+[.25]*8)
        track['downbeats'].insert(4, track['downbeats'][3]+.08)
        result = analyze(track)
        json.dumps(result, allow_nan=False)
        roles = [row['role'] for row in result['bars']]
        self.assertEqual(len(roles), 64)
        self.assertEqual(roles[0], 'intro')
        self.assertEqual(roles[8], 'drop')
        self.assertEqual(roles[16], 'groove')
        self.assertEqual(roles[25], 'breakdown')
        self.assertEqual(roles[32], 'build')
        self.assertEqual(roles[-1], 'outro')

    def test_shifted_structure_and_ambiguous_repeats(self):
        for period in [8, 16, 32]:
            pattern = [float(i % period == 3) for i in range(100)]
            self.assertEqual(cycles(pattern)[-1], dict(bars=period, offset=3, repeats=sum(pattern)))
        self.assertEqual(cycles([1]*100), [])
        self.assertEqual(cycles([0]*100), [])

    def test_interrupted_observations_do_not_confirm_an_ending(self):
        rows = [dict(start=0, end=6, observed=True, prominence=.8),
                dict(start=6, end=9, observed=False, prominence=0)]
        self.assertFalse(vocal_phrases(rows, 2)[0]['end_supported'])

    def test_protect_vocal_across_two_bar_pause_and_allow_explicit_correction(self):
        tracks = [song(i, [1]*45) for i in range(2)]
        tracks[0]['vocals'] = [
            dict(start=0, end=66.1, observed=True, prominence=.7),
            dict(start=66.1, end=70.2, observed=True, prominence=.01),
            dict(start=70.2, end=90, observed=True, prominence=.7)]
        settings = dict(a_cue=60.15, b_cue=2.15, bars=8)
        with self.assertRaisesRegex(ValueError, 'vocal gaps'):
            joint_plan(tracks, {'0':settings}, engine='v2')
        settings['vocal_ending'] = 66.
        join = joint_plan(tracks, {'0':settings}, engine='v2')['joins'][0]
        self.assertEqual(join['phrase']['bar'], 4)
        self.assertEqual(join['a_cue'], 60.15)

    def test_shared_structure_and_energy_help_ranking(self):
        a = dict(role='groove', energy=.9, periods=[8,16], strength=.7)
        self.assertLess(rank(a, a), rank(a, dict(a, periods=[])))
        self.assertLess(rank(a, a), rank(a, dict(a, role='breakdown', energy=.2)))

    def test_classic_is_independent(self):
        tracks = [evidence(i, seconds=40) for i in range(2)]
        edit = {'0':dict(a_cue=24.15, b_cue=.15, bars=4)}
        before = joint_plan(tracks, edit)
        for track in tracks:
            track['music'] = analyze(track)
        self.assertEqual(before, joint_plan(tracks, edit))
