import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import numpy as np
import soundfile as sf

from backend.app.config import Settings
from backend.app.playlist import benchmark, studio
from backend.app.playlist.jobs import Unmixable
from backend.app.playlist.studio import PIPE
from backend.app.web import create_app
from backend.app.workflow import Workflow
from scripts.setup_timeline import sha256

RATE = 22050


def music(seed, seconds):
    """Irregular decaying tones, unique per seed."""
    rng = np.random.default_rng(seed)
    x = np.zeros(seconds*RATE, dtype='float32')
    for start in np.sort(rng.random(seconds*6)*(seconds-1)):
        i, t = int(start*RATE), np.arange(2200)/RATE
        x[i:i+2200] += .3*rng.random()*np.sin(2*np.pi*rng.uniform(80, 4000)*t)*np.exp(-t*40)
    return x


class LocatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        root = Path(cls.folder.name)
        a, b, c = (music(i, 130) for i in range(3))
        fade = np.clip((np.arange(120*RATE)/RATE-58)/8, 0, 1)
        # The recording plays a from 0:05 and b from 0:10, handing over at 1:02.
        mix = a[5*RATE:125*RATE]*(1-fade)
        mix[50*RATE:] += (b[10*RATE:80*RATE]*fade[50*RATE:])
        cls.sources = []
        for name, x in dict(a=a, b=b, c=c, mix=mix, short=mix[40*RATE:75*RATE]).items():
            sf.write(root/(name+'.wav'), x, RATE)
            cls.sources.append(dict(name=name, path=str(root/(name+'.wav'))))
        cls.root, cls.settings = root, Settings(data_root=root, min_free_bytes=0)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_finds_the_handoff_and_refuses_wrong_songs_or_order(self):
        a, b, c, mix, short = self.sources
        found = benchmark.find(mix['path'], [a, b], self.settings)
        self.assertAlmostEqual(found['seconds'], 62, delta=4)
        for pair, name in (([a, c], 'c'), ([b, a], None)):
            with self.assertRaisesRegex(ValueError, 'Could not find '+(name or '')):
                benchmark.find(mix['path'], pair, self.settings)
        with self.assertRaisesRegex(ValueError, '30 seconds'):
            benchmark.find(short['path'], [a, b], self.settings)

    def test_block_decoding_matches_one_pass(self):
        whole = benchmark.envelope(self.sources[0]['path'], self.settings)
        self.assertEqual(whole.shape[1], 28)
        self.assertAlmostEqual(len(whole)/benchmark.FPS, 130, delta=.1)
        real = benchmark.subprocess.Popen
        class Small:
            def __init__(self, *args, **kw):
                self.p = real(*args, **kw); self.stdout = self
            def read(self, n): return self.p.stdout.read(n)
            def close(self): self.p.stdout.close()
            def wait(self): return self.p.wait()
        source = Path(benchmark.__file__).read_text(encoding='utf8').replace('13000*HOP', '500*HOP')
        space = dict(benchmark.__dict__)
        exec(compile(source.split('def match(')[0].replace('from .dj_stems', 'from backend.app.playlist.dj_stems'), 'blocks', 'exec'), space)
        blocks = space['envelope'](self.sources[0]['path'], self.settings)
        self.assertEqual(blocks.shape, whole.shape)
        np.testing.assert_allclose(blocks[2:-2], whole[2:-2], atol=1e-3)


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.settings = Settings(data_root=self.root, min_free_bytes=0)
        self.w = Workflow(self.settings)
        self.client = TestClient(create_app(self.settings), base_url='http://localhost')
        self.url = '/api/v1/studio'

    def finished(self, blind, names=('one', 'two'), sides=('spotify', 'v2'), **extra):
        payload = dict(pipeline=PIPE, mode='benchmark', sources=[dict(name=n, content_hash=n) for n in names])
        if blind:
            payload['recording'] = 'recording'
        identity = self.w.enqueue('playlist', payload)['id']
        self.w.claim('test')
        folder = self.root/'tmp'/('workflow-'+identity)
        folder.mkdir()
        clips = []
        for slot, side in zip('ab', sides if blind else ('v2',)):
            path = folder/(slot+'.mp3')
            path.write_bytes(slot.encode()*100)
            clip = dict(side=side, label=dict(v2='AI-DJ V2', spotify='Spotify Mix')[side], audio_hash=sha256(path))
            clip.update(dict(plan=dict(joins=[dict(technique=dict(label='Phrase exchange', applied='exchange'), bars=8, b_cue=3.)]))
                        if side == 'v2' else dict(found=dict(seconds=61.)))
            clips.append(clip)
        result = dict(build=benchmark.build(), blind=blind, source_hashes=list(names), clips=clips)
        self.w.finish(identity, 'test', 'succeeded', {**result, **extra})
        return self.url+'/'+identity

    def vote(self, url, choice, **extra):
        return self.client.post(url+'/vote', json=dict(choice=choice, listened=True, tags=dict(a=['Energy loss'], b=['Timing']), **extra))

    def state(self):
        return self.client.get(self.url).json()

    def test_blind_result_stays_sealed_and_never_trains(self):
        url = self.finished(True)
        text = self.client.get(self.url).text
        for secret in ('Spotify Mix', 'AI-DJ V2', 'Phrase exchange', '61.0'):
            self.assertNotIn(secret, text)
        reply = self.vote(url, 'b').json()
        self.assertEqual([c['label'] for c in reply['reveal']], ['Spotify Mix', 'AI-DJ V2'])
        state = self.state()
        self.assertEqual((state['benchmark']['blind']['v2'], state['benchmark']['blind']['spotify']), (1, 0))
        self.assertEqual(state['benchmark']['blind']['weaknesses'], [dict(tag='Timing', v2=1, spotify=0)])
        self.assertEqual(state['examples'], [])
        self.assertEqual(sum(state['counts'].values()), 0)

    def test_scorecard_needs_spotify_listening_and_counts_separately(self):
        url = self.finished(False)
        self.assertEqual(self.client.get(url+'/audio/b').status_code, 404)
        self.assertEqual(self.vote(url, 'b').status_code, 422)
        self.assertEqual(self.vote(url, 'b', spotify=True).status_code, 200)
        state = self.state()['benchmark']
        self.assertEqual(state['blind']['pairs'], 0)
        self.assertEqual(state['sighted']['spotify'], 1)
        self.assertEqual(state['sighted']['techniques'], [dict(label='Phrase exchange', pairs=1, lost=1)])

    def test_unmixable_pairs_count_against_v2(self):
        url = self.finished(True, clips=[], unplaced='No safe transition')
        self.assertEqual(self.vote(url, 'a').status_code, 422)
        row = self.state()['benchmark']['blind']
        self.assertEqual((row['pairs'], row['unplaced'], row['level']), (1, 1, 0))

    def test_unsure_beat_checks_are_tracked_but_not_shown_before_the_verdict(self):
        url = self.finished(True)
        job = self.w.job(url.split('/')[-1], internal=True)
        job['result']['clips'][1]['verified'] = False
        with self.w.db.connection() as c:
            c.execute('UPDATE workflow_jobs SET result_json=? WHERE id=?', (json.dumps(job['result']), job['id']))
        self.assertNotIn('nverified": true', self.client.get(self.url).text.replace('":true', '": true'))
        self.assertTrue(self.vote(url, 'good').json()['reveal'][1]['unverified'])
        self.assertEqual(self.state()['benchmark']['blind']['unverified'], dict(pairs=1, level=1))

    def test_repeats_and_older_versions_do_not_inflate_the_tally(self):
        self.vote(self.finished(True), 'a')
        self.vote(self.finished(True), 'b')
        self.vote(self.finished(True, names=('two', 'one')), 'good')
        self.vote(self.finished(True, names=('x', 'y'), build='previous'), 'b')
        state = self.state()['benchmark']
        self.assertEqual(state['older'], 1)
        row = state['blind']
        self.assertEqual((row['pairs'], row['v2'], row['good'], row['spotify'], row['level']), (2, 1, 1, 0, 2))
        self.assertTrue(0 < row['interval'][0] < 1)

    def start(self, count, body=b''):
        sources = [dict(id=str(i), name=str(i), path=str(i), content_hash=str(i)) for i in range(4)]
        with patch.object(Workflow, 'catalog', return_value=sources):
            return self.client.post(self.url+'/benchmark', content=body, headers={'X-Sources': json.dumps([str(i) for i in range(count)])})

    def test_one_recording_covers_every_neighbouring_pair(self):
        ids = self.start(4, b'audio').json()['ids']
        jobs = [self.w.job(i, internal=True)['payload'] for i in ids]
        self.assertEqual([[s['id'] for s in p['sources']] for p in jobs], [['0', '1'], ['1', '2'], ['2', '3']])
        self.assertEqual(len({p['recording'] for p in jobs}), 1)
        self.assertEqual(jobs[0]['recording_hash'], sha256(Path(jobs[0]['recording'])))
        ids = self.start(2).json()['ids']
        self.assertNotIn('recording', self.w.job(ids[0], internal=True)['payload'])
        before = len(list((self.root/'uploads').iterdir()))
        self.assertEqual(self.start(1, b'audio').status_code, 422)
        self.assertEqual(len(list((self.root/'uploads').iterdir())), before)

    def generate(self, recording, mixing):
        x = np.random.default_rng(1).normal(0, .1, (90*44100, 2)).astype('float32')
        source = self.root/'spotify.wav'
        sf.write(source, x, 44100)
        payload = dict(sources=[dict(name=n, path=n, content_hash=n) for n in 'ab'])
        if recording:
            payload.update(recording=str(source), recording_hash=sha256(source))
        work = self.root/'work'
        work.mkdir(exist_ok=True)
        def clip(store, job, owner, project, folder, name, stage, unverified):
            self.assertTrue(unverified)
            if mixing:
                raise Unmixable('No safe transition')
            sf.write(folder/'clip-v2.wav', x[:36*44100]*.3, 44100, subtype='FLOAT')
            return dict(plan=dict(joins=[]), audit=dict(status='uncertain'), raw=folder/'clip-v2.wav')
        with patch.object(studio, 'mix_clip', side_effect=clip), patch.object(self.w, 'live', return_value=True), \
                patch.object(benchmark, 'find', return_value=dict(seconds=45., scores=[1., 1.])):
            return benchmark.generate(self.w, dict(id='x', payload=payload), 'o', work, lambda *_: None), work

    def test_clips_get_the_same_length_level_and_bandwidth(self):
        result, work = self.generate(True, False)
        self.assertEqual({c['side'] for c in result['clips']}, {'v2', 'spotify'})
        self.assertEqual([c['verified'] for c in result['clips'] if c['side'] == 'v2'], [False])
        self.assertLessEqual(abs(result['clips'][0]['lufs']-result['clips'][1]['lufs']), .3)
        for slot in 'ab':
            y, rate = sf.read(work/(slot+'.mp3'))
            self.assertAlmostEqual(len(y)/rate, 36, delta=.1)
            power = abs(np.fft.rfft(y[rate:rate*5, 0]))**2
            freqs = np.fft.rfftfreq(rate*4, 1/rate)
            self.assertLess(power[freqs > 17000].mean(), .001*power[(freqs > 8000) & (freqs < 12000)].mean())
        self.assertEqual(sorted(f.name for f in work.iterdir()), ['a.mp3', 'b.mp3'])
        json.dumps(result, allow_nan=False)

    def test_scorecard_has_only_v2_and_unmixable_pairs_finish(self):
        result, work = self.generate(False, False)
        self.assertEqual([c['side'] for c in result['clips']], ['v2'])
        self.assertTrue((work/'a.mp3').is_file())
        result, _ = self.generate(True, True)
        self.assertEqual((result['clips'], result['unplaced']), ([], 'No safe transition'))


if __name__ == '__main__':
    unittest.main()
