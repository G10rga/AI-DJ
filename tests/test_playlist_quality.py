from pathlib import Path
import shutil
import tempfile
import unittest

import numpy as np
import soundfile as sf

from backend.app.config import Settings
from backend.app.playlist.planner import automation
from backend.app.playlist.quality import assess, correction, evaluate, rebalance, score
from backend.app.playlist.render import RATE


class QualityTests(unittest.TestCase):
    def setUp(self):
        beats = np.arange(17)*.5
        self.join = dict(id='original', start=1., duration=8., phrase=dict(bar=2),
                         output_beats=beats.tolist(), a_beats=beats.tolist(), b_beats=beats.tolist(),
                         automation=automation('blend'))
        self.evidence = [dict(vocals=[], features=[]) for _ in range(2)]

    def test_clashes_are_distinct_from_measured_failures(self):
        rows = [dict(level=-15., bass=-22., attack_ms=0) for _ in range(16)]
        a = [dict(r, bass=-23.) for r in rows]
        b = [dict(r, bass=-23., attack_ms=80) for r in rows]
        for i in (4, 5):
            rows[i]['bass'] = -17.
        for index, track in enumerate(self.evidence):
            track['vocals'] = [dict(start=0, end=3, observed=True, prominence=.6)]
            track['features'] = [dict(start=0, end=3, chroma=np.eye(12)[index].tolist())]
        report = assess(self.join, rows, [a,b], 0, self.evidence)
        self.assertEqual(report['issues'], [dict(kind='bass buildup', beats=[4,5])])
        self.assertEqual(len(report['warnings']), 3)
        self.assertTrue(correction(self.join, dict(quality=report)))
        self.assertEqual(min(p[1] for p in self.join['automation']['a']['low']), -4)

    def test_manual_settings_and_abrupt_edges_are_protected(self):
        check = dict(quality=dict(issues=[dict(kind='energy dip', beats=[3,4])]))
        for phrase in [dict(manual=True), dict(custom_deck=True)]:
            self.join['phrase'] = phrase
            self.assertFalse(correction(self.join, check))
        self.join['phrase'] = {}
        self.join['technique'] = dict(requested='progressive')
        self.assertFalse(correction(self.join, check))
        self.join.pop('technique')
        check['quality']['issues'][0]['kind'] = 'abrupt edge'
        self.assertFalse(correction(self.join, check))

    def render_defect(self, root, factor):
        binary = shutil.which('ffmpeg') or 'D:/Tools/ffmpeg-9.0.2-essentials_build/bin/ffmpeg.exe'
        if not Path(binary).is_file() or not shutil.which('node'):
            self.skipTest('Requires FFmpeg and Node')
        plan = dict(id='plan', duration=10., tracks=[dict(start=i, duration=9.) for i in (0,1)],
                    joins=[self.join])
        paths = []
        for offset in (0, 1):
            t = np.arange(9*RATE)/RATE+offset
            audio = .04*np.sin(2*np.pi*440*t)*np.where((t>=4)&(t<6),factor,1.)
            paths.append(root/f'{offset}.wav')
            sf.write(paths[-1], np.column_stack([audio,audio]), RATE, subtype='FLOAT')
        audit = dict(status='aligned', plan_id='plan', joins=[dict(status='aligned', candidate_id='original')])
        return evaluate(plan, paths, Settings(data_root=root, ffmpeg=binary), root,
                        lambda:True, audit, self.evidence)

    def test_verified_surge_repair_through_real_dsp(self):
        with tempfile.TemporaryDirectory() as root:
            plan, path, audit = self.render_defect(Path(root), 2.9)
            self.assertEqual(audit['status'], 'aligned')
            self.assertTrue(audit['joins'][0]['repair']['accepted'])
            self.assertEqual(plan['id'], audit['plan_id'])
            self.assertNotEqual(plan['joins'][0]['id'], 'original')
            self.assertTrue(path.is_file())

    def test_verified_energy_repair_through_real_dsp(self):
        with tempfile.TemporaryDirectory() as root:
            _, _, audit = self.render_defect(Path(root), .22)
            self.assertEqual(audit['status'], 'aligned')
            repair = audit['joins'][0]['repair']
            self.assertTrue(repair['accepted'])
            self.assertEqual(repair['before']['issues'][0]['kind'], 'energy dip')
            self.assertEqual(repair['after']['issues'], [])

    def test_unrepairable_surge_restores_original(self):
        with tempfile.TemporaryDirectory() as root:
            plan, path, audit = self.render_defect(Path(root), 8)
            self.assertEqual(audit['status'], 'quality')
            self.assertFalse(audit['joins'][0]['repair']['accepted'])
            self.assertEqual(plan['id'], 'plan')
            samples, _ = sf.read(path)
            self.assertGreater(np.max(abs(samples)), .3)

    def test_supporting_deck_ducking_and_solo_edges(self):
        check = dict(quality=dict(warnings=[
            dict(kind='possible double kicks', beats=[2,3]),
            dict(kind='possible vocal overlap', beats=[10,11]),
            dict(kind='contrasting pitch profiles', beats=[10,11])]))
        self.assertTrue(rebalance(self.join, check, 5))
        a,b = self.join['automation']['a'],self.join['automation']['b']
        self.assertEqual(min(y for _,y in a['mid']),-5)
        self.assertEqual(min(y for _,y in b['low']),-5)
        for curve in [a['mid'],b['low']]:
            self.assertEqual(curve[0], [0,0])
            self.assertEqual(curve[-1], [1,0])

    def test_rebalance_preserves_manual_and_uncertain_artifacts(self):
        check = dict(quality=dict(warnings=[dict(kind='high separation residual',beats=[])]))
        self.assertFalse(rebalance(self.join,check,5))
        check['quality']['warnings'] = [dict(kind='possible double kicks',beats=[3,5])]
        self.join['technique'] = dict(requested='percussion')
        self.assertFalse(rebalance(self.join,check,5))
        self.join['technique']['requested']='auto'
        self.join['phrase']['custom_deck']=True
        self.assertFalse(rebalance(self.join,check,5))

    def test_new_risks_and_energy_loss_block_selection(self):
        def row(beats, level=-15):
            return dict(status='aligned', levels=dict(beat_dbfs=[level]*4),
                        quality=dict(beat_bass_dbfs=[-22]*4, warnings=[
                            dict(kind='possible double kicks',beats=beats)]))
        before=row([0,1,2])
        self.assertIsNotNone(score(before,row([0,1])))
        self.assertIsNone(score(before,row([1,3])))
        self.assertIsNone(score(before,row([], -20)))
