import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from backend.app.playlist import cues, dj_stems, dj_training, learning, stems
from backend.app.playlist.musical import analyze
from backend.app.playlist.planner import digest, joint_plan
from backend.app.playlist.techniques import LIBRARY
from tests.test_playlist_musical import song


def gains(name, bars=8, bar=4, noise=0., seed=0):
    offsets = np.arange(-40, 41, dtype=float)
    g = dj_stems.expected(name, bars, bar, offsets)
    return offsets*.5+100, g+np.random.default_rng(seed).normal(0, noise, g.shape)


class StemMeasurementTests(unittest.TestCase):
    def test_every_technique_is_recognized_from_its_own_curves(self):
        for name in LIBRARY:
            for bars, bar in ((16, 8), (16, 4)):
                times, g = gains(name, bars, bar, noise=.02)
                if name != 'vocal':
                    g[3] = np.nan
                roles = ('build', 'drop') if name == 'breakdown' else ('groove', 'groove')
                found = dj_stems.classify(times, g, .5, 100., keys_match=name == 'harmonic', roles=roles)
                self.assertEqual(found['technique'], name, (bars, bar, found['reason']))
                json.dumps(found, allow_nan=False)

    def test_abstains_or_reports_a_cut(self):
        times, g = gains('exchange', 16)
        random = np.random.default_rng(2).random(g.shape)
        self.assertIsNone(dj_stems.classify(times, random, .5, 100.)['technique'])
        self.assertIsNone(dj_stems.classify(times, np.full(g.shape, np.nan), .5, 100.)['technique'])
        cut = np.stack([np.tile(times < 100, (4, 1)), np.tile(times >= 100, (4, 1))], 2).astype(float)
        self.assertEqual(dj_stems.classify(times, cut, .5, 100.)['technique'], 'cut')

    def test_conditional_techniques_need_their_musical_requirement(self):
        times, g = gains('harmonic', 16)
        self.assertNotIn('harmonic', dj_stems.classify(times, g, .5, 100.)['fits'])
        times, g = gains('breakdown', 16)
        self.assertNotIn('breakdown', dj_stems.classify(times, g, .5, 100., roles=('groove', 'groove'))['fits'])

    def test_ruled_out_technique_still_blocks_a_runner_up(self):
        times, g = gains('vocal', 16)
        with patch.object(dj_stems, 'possible', return_value=['exchange', 'progressive', 'percussion']):
            found = dj_stems.classify(times, g, .5, 100.)
            with patch.object(dj_stems, 'SHAPE', 1.):
                loose = dj_stems.classify(times, g, .5, 100.)
        self.assertIsNone(found['technique'])
        self.assertIsNone(loose['technique'])
        self.assertIn('requirement was not detected', loose['reason'])
        self.assertNotIn('vocal', loose['fits'])

    def test_gain_recovery_from_mixed_spectra(self):
        rng = np.random.default_rng(1)
        frames = 40*dj_stems.STEM_FPS
        a, b = rng.random((2, 4, frames, 32))+.1
        clock = np.arange(frames)/dj_stems.STEM_FPS
        fade = np.interp(clock, [15, 25], [0, 1])[None, :, None]
        times, g, error = dj_stems.gains(a*(1-fade)+b*fade, a, b, 0., .5, 15., 25.)
        truth = np.interp(times, [15, 25], [0, 1])
        self.assertLess(np.nanmax(abs(g[:, :, 1]-truth)), .06)
        self.assertLess(np.nanmax(abs(g[:, :, 0]-(1-truth))), .06)
        self.assertAlmostEqual(dj_stems.handoff(times, g), 20, delta=1)
        self.assertLess(np.nanmedian(error), .01)

    def audio(self):
        """Forty seconds of irregular hits, optionally looped exactly."""
        rng = np.random.default_rng(4)
        x = np.zeros(80*dj_stems.RATE, dtype='float32')
        for start in np.sort(rng.random(260)*79):
            i = int(start*dj_stems.RATE)
            tone = np.sin(2*np.pi*rng.uniform(80, 4000)*np.arange(1100)/dj_stems.RATE)*np.exp(-np.arange(1100)/250)
            x[i:i+1100] += tone[:len(x[i:i+1100])]*rng.random()
        return x

    def loader(self, files):
        def load(name, start, seconds):
            x, count = files[name], round(seconds*dj_stems.RATE)
            i = round(start*dj_stems.RATE)
            part = np.zeros(count, dtype='float32')
            chunk = x[max(0, i):max(0, i+count)]
            part[max(0, -i):max(0, -i)+len(chunk)] = chunk
            return part
        return load

    def test_locates_within_a_frame_and_keeps_review_for_identical_loops(self):
        x = self.audio()
        load = self.loader(dict(mix=x[10*dj_stems.RATE:], song=x))
        found = dj_stems.locate('mix', 'song', (20., 32.), lambda t: t+10.6, 1., load)
        self.assertAlmostEqual(dj_stems.at(found, 20.), 30., delta=.01)
        self.assertGreater(found['score'], .95)
        self.assertFalse(found['moved'])
        self.assertAlmostEqual(found['rate'], 1., places=3)
        # A clearly wrong review is corrected and disclosed.
        found = dj_stems.locate('mix', 'song', (20., 32.), lambda t: t+16., 1., load)
        self.assertAlmostEqual(dj_stems.at(found, 20.), 30., delta=.01)
        self.assertTrue(found['moved'])
        # Exact loops cannot justify leaving the reviewed cue.
        loop = np.tile(x[:round(2.003*dj_stems.RATE)], 40)
        found = dj_stems.locate('mix', 'song', (20., 32.), lambda t: t, 1., self.loader(dict(mix=loop, song=loop)))
        self.assertFalse(found['moved'])


class CueModelTests(unittest.TestCase):
    def events(self, informative, count=20):
        rng = np.random.default_rng(3)
        rows = []
        for i in range(count):
            x = rng.random((90, len(cues.FEATURES)))
            x[:, 0] = np.linspace(0, 1, 90)
            x[:, 1] = x[:, 0]**2
            index = int(np.argmax(x[:, 2])) if informative else int(rng.integers(90))
            rows.append(dict(x=x, times=np.arange(90)*2., index=index, hashes=[str(2*i), str(2*i+1)]))
        return rows

    def test_learns_structure_but_not_noise(self):
        signal = cues.evaluate(self.events(True))
        self.assertTrue(signal['beats_baseline'])
        self.assertGreater(signal['model']['percentile'], .9)
        noise = cues.evaluate(self.events(False))
        self.assertFalse(noise['beats_baseline'])

    def test_held_out_songs_never_train(self):
        rows = self.events(True, 6)
        rows[3]['hashes'] = [rows[0]['hashes'][1], 'new']
        self.assertEqual([r['hashes'] for r in cues.disjoint(rows, 0)], [rows[i]['hashes'] for i in (1, 2, 4, 5)])

    def test_density_is_normalized_and_minimum_data_is_enforced(self):
        rows = self.events(True, cues.MINIMUM-1)
        with self.assertRaisesRegex(ValueError, 'at least'):
            cues.fit(dict(exit=rows, entry=rows))
        self.assertAlmostEqual(cues.density(cues.fit_side(rows, [0, 1, 2], 3.), rows[0]['x']).sum(), 1.)

    def test_bars_are_finite_with_missing_vocals(self):
        track = song(0, [.3]*8+[1]*30)
        track['music'] = analyze(track)
        track['vocals'] = []
        times, x = cues.bars(track)
        self.assertEqual(x.shape, (len(times), len(cues.FEATURES)))
        self.assertTrue(np.isfinite(x).all())


class TrainingTests(unittest.TestCase):
    def model(self, earned):
        side = dict(columns=[2], center=[0.], scale=[1.], weights=[2.], evaluation=dict(beats_baseline=True))
        model = dict(version=dj_training.MODEL, examples=20, sides=dict(
            exit=side, entry=dict(side, evaluation=dict(beats_baseline=earned))))
        model['id'] = digest(model)
        return model

    def test_estimate_is_bound_to_the_exact_review(self):
        example = dict(review_revision=2, decision=dict(mix_start=1.), sources=[dict(content_hash=h) for h in 'ab'])
        row = dict(version=dj_stems.VERSION, label_origin=dj_stems.ORIGIN, human_confirmed=False, review_revision=2,
                   decision_hash=dj_stems.decision_hash(example['decision']), recording_hash='r', source_hashes=['a', 'b'])
        self.assertTrue(dj_stems.current(row, example, 'r'))
        for change in (dict(review_revision=1), dict(source_hashes=['b', 'a']), dict(human_confirmed=True), dict(version='old')):
            self.assertFalse(dj_stems.current({**row, **change}, example, 'r'))
        self.assertFalse(dj_stems.current(row, dict(example, decision=dict(mix_start=1.1)), 'r'))

    def test_only_sides_that_beat_the_baseline_influence_a_bounded_cost(self):
        pair = [song(i, [1]*40) for i in range(2)]
        for t in pair:
            t['music'] = analyze(t)
        tip = dj_training.tips(self.model(False), pair)
        self.assertEqual(list(tip[0]['sides']), ['exit'])
        self.assertEqual(set(dj_training.tips(self.model(True), pair)[0]['sides']), {'exit', 'entry'})
        join = joint_plan(pair, engine='v2', reference_tips=tip)['joins'][0]
        change = join['cost']-join['reference']['base_cost']
        self.assertAlmostEqual(change, dj_training.WEIGHT*join['scores']['reference'])
        self.assertLessEqual(change, dj_training.WEIGHT)
        edit = {'0': dict(a_cue=60.15, b_cue=2.15, bars=8)}
        self.assertNotIn('reference', joint_plan(pair, edit, engine='v2', reference_tips=tip)['joins'][0])

    def test_unproven_stale_or_changed_models_are_refused(self):
        model = self.model(False)
        model['sides']['exit']['evaluation']['beats_baseline'] = False
        model['id'] = digest({k: v for k, v in model.items() if k != 'id'})
        with self.assertRaisesRegex(ValueError, 'has not beaten'):
            dj_training.tips(model, [])
        model['examples'] = 99
        with self.assertRaisesRegex(ValueError, 'changed'):
            dj_training.tips(model, [])
        good = dict(job='j', title='Mix', created='now', stale=False, model=self.model(False))
        bad = dict(good, model=dict(model))
        with patch.object(dj_training, 'latest', return_value=dict(d=good)):
            self.assertEqual([v['id'] for v in dj_training.available(None)], ['dj:j'])
            ranker = learning.train(None, 'dj:j')
            self.assertEqual(ranker['usable'], ['exit'])
            self.assertEqual(ranker['id'], digest({k: v for k, v in ranker.items() if k != 'id'}))
        for row in (bad, dict(good, stale=True), dict(good, model=None)):
            with patch.object(dj_training, 'latest', return_value=dict(d=row)):
                self.assertEqual(dj_training.available(None), [])
                with self.assertRaises(ValueError):
                    learning.train(None, 'dj:j')

    def test_unlocated_songs_and_missing_bars_are_not_examples(self):
        track = song(0, [1]*40)
        track['music'] = analyze(track)
        mapping = dict(score=.9, mix_seconds=0., source_seconds=10., rate=1.)
        row = dict(alignment=[mapping, dict(mapping, score=.1)], source_hashes=['a', 'b'], position=0,
                   handoff=dict(outgoing_seconds=20., incoming_seconds=20.), marked_seconds=[5, 15])
        rows = dj_training.events([row], dict(a=track, b=track))
        self.assertEqual([len(rows['exit']), len(rows['entry'])], [1, 0])
        self.assertAlmostEqual(rows['exit'][0]['times'][rows['exit'][0]['index']], 20, delta=1.1)
        far = dict(row, handoff=dict(outgoing_seconds=9000., incoming_seconds=0.))
        self.assertEqual(dj_training.events([far], dict(a=track, b=track))['exit'], [])


class SeparationRuntimeTests(unittest.TestCase):
    def test_gpu_is_preferred_and_failure_falls_back_to_cpu(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            settings = SimpleNamespace(data_root=root)
            with self.assertRaisesRegex(ValueError, 'Install HDemucs'):
                stems.separate([], settings, root)
            script = 'Scripts/python.exe' if stems.os.name == 'nt' else 'bin/python'
            files = ['separation/gpu-venv/'+script, 'timeline/venv/'+script, 'separation/models/hdemucs_high_trained.pt',
                     *('separation/models/hdemucs_high_gpu.'+e for e in ('onnx', 'npz', 'json'))]
            for name in files:
                (root/name).parent.mkdir(parents=True, exist_ok=True)
                (root/name).touch()
            calls = []
            def run(command, **_):
                calls.append(command[2])
                if fail and command[2].endswith('_gpu'):
                    raise subprocess.CalledProcessError(1, command)
                (root/'stem-versions.json').write_text(json.dumps(dict(module=command[2])))
            for fail, expected in ((False, ['scripts.playlist_stems_gpu']),
                                   (True, ['scripts.playlist_stems_gpu', 'scripts.playlist_stems'])):
                calls.clear()
                with patch.object(stems.subprocess, 'run', side_effect=run):
                    used = stems.separate([], settings, root)
                self.assertEqual(calls, expected)
                self.assertEqual(used['runtime']['module'], expected[-1])
            (root/files[-1]).unlink()
            self.assertEqual([m for m, _ in stems.runtimes(settings)], ['scripts.playlist_stems'])


if __name__ == '__main__':
    unittest.main()
