import tempfile
import unittest
from pathlib import Path

import numpy as np
import soundfile as sf

from backend.app.playlist.planner import joint_plan
from backend.app.playlist.v2 import inspect_mix, propose, remember_failures
from tests.test_playlist import evidence


class V2Tests(unittest.TestCase):
    def test_gap_and_manual_control(self):
        tracks = [evidence(i, seconds=90, prominence=.01) for i in range(2)]
        edit = {'0': dict(a_cue=60.15, b_cue=2.15, bars=8)}
        with self.assertRaisesRegex(ValueError, 'vocal gaps'):
            joint_plan(tracks, edit, engine='v2')
        for track in tracks:
            track['vocals'][0]['observed'] = True
        plan = joint_plan(tracks, edit, engine='v2')
        join = plan['joins'][0]
        self.assertEqual(join['phrase']['bar'], 4)
        self.assertEqual(join['a_cue'], 60.15)
        tracks[0]['vocals'] = [
            dict(start=0, end=68, prominence=.8, observed=True),
            dict(start=68, end=69, prominence=.01, observed=True),
            dict(start=69, end=90, prominence=.8, observed=True)]
        with self.assertRaisesRegex(ValueError, 'vocal gaps'):
            joint_plan(tracks, edit, engine='v2')
        edit['0']['preset'] = 'blend'
        self.assertEqual(joint_plan(tracks, edit, engine='v2')['joins'][0]['preset'], 'blend')

    def test_retry_changes_the_unreliable_source_window(self):
        tracks = [evidence(i, seconds=90, prominence=.01) for i in range(2)]
        for track in tracks:
            track['vocals'][0]['observed'] = True
        def option(a, b, cost):
            join = propose(*tracks, dict(a_cue=a, b_cue=b, bars=4))[0]
            return dict(join, cost=cost)
        first = option(60.15, 2.15, 0)
        repeat = option(60.15, 4.15, .01)
        alternative = option(62.15, 2.15, .1)
        windows = {}
        remember_failures(windows, first, dict(join=0, checks=[
            dict(side='a', stage='original', status='uncertain'),
            dict(side='b', stage='prepared', status='uncertain')]))
        plan = joint_plan(tracks, engine='v2', failed_windows=windows,
                          pools={(0, False): [repeat, alternative]})
        self.assertEqual(plan['joins'][0]['placement_id'], alternative['id'])

    def test_rendered_levels(self):
        plan = {'joins': [dict(start=1, output_beats=list(range(9)))]}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'mix.wav'
            for level, status in [(.1, 'aligned'), (0, 'levels'), (.6, 'levels')]:
                audio = np.full((9000, 2), .1)
                audio[4000:6000] = level
                sf.write(path, audio, 1000)
                audit = dict(joins=[dict(status='aligned')], status='aligned')
                inspect_mix(plan, path, audit)
                self.assertEqual(audit['status'], status)
                self.assertEqual(audit['joins'][0]['status'], status)
