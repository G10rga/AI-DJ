import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app.playlist.learning import fit, predict, recommendations, train
from backend.app.playlist.planner import joint_plan, digest
from backend.app.planning.decision_learning import VERSION
from scripts.setup_timeline import sha256
from tests.test_playlist_musical import song


def rows():
    return [dict(x=[i/10]*130, y=[.5+i*.02, .8, .1, .2, .5], durations=[200, 200],
                 position=i, review_revision=1, source_hashes=[str(i), str(i+1)]) for i in range(8)]


class ReferenceRankingTests(unittest.TestCase):
    def test_no_leakage_and_baseline(self):
        data = rows()
        model = fit(data)
        self.assertEqual(model['split']['excluded'], [5])
        self.assertEqual(model['evaluation']['examples'], 2)
        self.assertIn('baseline', model['evaluation'])
        data[-1]['y'][0] = .2
        data[-1]['x'][0] = 20
        other = fit(data)
        self.assertEqual(model['coefficients'], other['coefficients'])
        self.assertEqual(model['mean'], other['mean'])
        self.assertNotEqual(model['evaluation'], other['evaluation'])
        self.assertFalse(model['active'])
        self.assertIsNone(fit(data[:2])['evaluation'])
        self.assertTrue(all(0 <= y <= 1 for y in predict(model, data[1]['x'])))

    def test_explicit_opt_in_and_manual_bypass(self):
        pair = [song(i, [1]*40) for i in range(2)]
        tip = dict(model_id='trial', normalized=[.6,.75,.1,.2,.7])
        base = joint_plan(pair, engine='v2')
        self.assertNotIn('reference', base['joins'][0])
        pools = {}
        for _ in range(2):
            report = joint_plan(pair, engine='v2', pools=pools, reference_tips=[tip])
            join = report['joins'][0]
            change = join['cost']-join['reference']['base_cost']
            self.assertAlmostEqual(change, .12*join['scores']['reference'])
            self.assertLessEqual(change, .12)
        edit = {'0': dict(a_cue=60.15, b_cue=2.15, bars=8)}
        manual = joint_plan(pair, edit, engine='v2', reference_tips=[tip])
        self.assertNotIn('reference', manual['joins'][0])
        self.assertEqual(manual['joins'], joint_plan(pair, edit, engine='v2')['joins'])
        with self.assertRaises(ValueError):
            joint_plan(pair, reference_tips=[tip])

    @patch('backend.app.playlist.dj_training.available', return_value=[])
    def test_snapshot_validation_and_stale_checkpoint(self, _):
        workflow = Mock()
        workflow.models.return_value = [dict(id='one',draft_id='dj',created_at='now',review_fingerprint='fp')]
        workflow.readiness.return_value = dict(title='DJ',examples=8,review_fingerprint='fp')
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            workflow.model.return_value = folder, dict(manifest_hash='original',review_fingerprint='fp')
            sample = rows()
            examples = [dict(position=r['position'], review_revision=1, decision=dict(reviewed=True,learn=True),
                             sources=[dict(content_hash=h) for h in r['source_hashes']]) for r in sample]
            data = dict(version=VERSION, rows=sample, snapshot=dict(examples=examples,
                        draft_id='dj',review_fingerprint='fp'))
            def write():
                path = folder/'dataset.json'
                path.write_text(json.dumps(data))
                (folder/'manifest.json').write_text(json.dumps(dict(files={'dataset.json':sha256(path)})))
            write()
            model = train(workflow, 'one')
            self.assertEqual(model['id'], digest({k:v for k,v in model.items() if k!='id'}))
            (folder/'dataset.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'dataset changed'):
                train(workflow, 'one')
            examples[0]['decision']['learn'] = False
            write()
            with self.assertRaisesRegex(ValueError, 'Unapproved'):
                train(workflow, 'one')
            workflow.readiness.return_value['review_fingerprint'] = 'new'
            with self.assertRaisesRegex(ValueError, 'reviews changed'):
                recommendations(workflow, model, [], [], lambda:None)
            model['mean'][0] = 0.
            with self.assertRaisesRegex(ValueError, 'checkpoint changed'):
                recommendations(workflow, model, [], [], lambda:None)
