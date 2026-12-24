import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from backend.app.config import Settings
from backend.app.web import create_app
from backend.app.workflow import Workflow
from backend.app.playlist.studio import PIPE, fit_preferences
from scripts.setup_timeline import sha256


class StudioTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        settings = Settings(data_root=self.root, min_free_bytes=0)
        self.w = Workflow(settings)
        self.client = TestClient(create_app(settings), base_url='http://localhost')
        self.url = '/api/v1/studio'

    def example(self, mode='techniques'):
        sources = [dict(name=name, content_hash=name) for name in ['one','two']]
        job = self.w.enqueue('playlist',dict(pipeline=PIPE,mode=mode,sources=sources))
        identity = job['id']
        self.w.claim('test')
        folder = self.root/'tmp'/('workflow-'+identity)
        folder.mkdir()
        clips = []
        for slot,key in zip('ab', ['percussion','exchange']):
            p = folder/(slot+'.mp3')
            p.write_bytes((slot*100).encode())
            join = dict(technique=dict(label=key,applied=key),bars=8,b_cue=32.)
            clips.append(dict(plan=dict(joins=[join]),label='Hidden',audio_hash=sha256(p)))
        self.w.finish(identity,'test','succeeded',dict(clips=clips,source_hashes=['one','two']))
        return self.url+'/'+identity

    def vote(self, url, choice='a', listened=True):
        return self.client.post(url+'/vote',json=dict(choice=choice,listened=listened,
                                                       tags=dict(a=[],b=['Timing'])))

    def test_blind_audio_and_immutable_verdict(self):
        url = self.example()
        self.assertEqual(self.client.get('/studio').status_code,200)
        state = self.client.get(self.url)
        self.assertNotIn('percussion',state.text)
        self.assertNotIn('Hidden',state.text)
        self.assertEqual(self.client.get(url+'/audio/a',headers={'Range':'bytes=0-10'}).status_code,206)
        self.assertEqual(self.client.get(url+'/audio/c').status_code,404)
        self.assertEqual(self.vote(url,listened=False).status_code,422)
        vote = self.vote(url).json()
        self.assertEqual(vote['reveal'][0]['technique'],'percussion')
        self.assertEqual(self.vote(url,'b').status_code,422)
        state = self.client.get(self.url).json()
        self.assertEqual(state['examples'][0]['winner'],'percussion')
        self.assertEqual(state['jobs'][0]['vote']['tags']['b'],['Timing'])

    def test_neutral_and_model_verdicts_excluded(self):
        for choice in ['good','bad']:
            self.assertEqual(self.vote(self.example(),choice).status_code,200)
        self.assertEqual(self.vote(self.example('reference')).status_code,200)
        state = self.client.get(self.url).json()
        self.assertFalse(state['examples'])
        self.assertEqual(state['counts']['bad'],1)
        self.assertEqual(self.client.post(self.url+'/train').status_code,422)

    def test_changed_audio_and_other_jobs_are_ineligible(self):
        url = self.example()
        (self.root/'tmp'/('workflow-'+url.split('/')[-1])/'a.mp3').write_bytes(b'changed')
        self.assertEqual(self.vote(url).status_code,422)
        job = self.w.enqueue('playlist',dict(pipeline='unrelated'))
        self.assertEqual(self.client.post(self.url+'/'+job['id']+'/cancel').status_code,404)
        self.assertEqual(self.w.job(job['id'])['status'],'queued')

    def test_model_minimum_and_disjoint_holdout(self):
        rows = [dict(winner='percussion',loser='exchange',sources=[str(i),str(i+1)]) for i in range(6)]
        with self.assertRaises(ValueError):
            fit_preferences(rows[:5])
        model = fit_preferences(rows)
        self.assertEqual(model['held_out'],6)
        self.assertGreater(model['weights']['percussion'],model['weights']['exchange'])
        for row in rows:
            row['sources'][0]='shared'
        self.assertIsNone(fit_preferences(rows)['accuracy'])

    def test_reference_import_needs_ordered_library_sources(self):
        self.assertEqual(self.client.post(self.url+'/import',content=b'audio',
            headers={'X-Sources':json.dumps(['unknown','unknown'])}).status_code,422)

