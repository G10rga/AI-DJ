"""Full-set routing, energy estimates, technique variety and order application."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.playlist import fullset
from backend.app.playlist.fullset import (
    Router, blocks, camelot, harmonic_distance, propose_order, remap, track_energy,
)
from backend.app.playlist.planner import automation
from backend.app.playlist.techniques import choose, perform
from backend.app.web import create_app
from backend.app.workflow import Workflow
from scripts.setup_timeline import sha256


def song(name, level=.2, bass=.5, activity=.1, tempo=124, key='A minor (estimate)', seconds=90):
    beats = np.arange(.15, seconds, 60/tempo).tolist()
    rows = [{'start': s, 'end': e, 'rms': level*(1.05 if i % 2 else .95), 'bass_rms': level*bass,
             'spectral_change': activity, 'chroma': [1/12]*12}
            for i, (s, e) in enumerate(zip(beats, beats[1:]))]
    return {'id': name, 'duration': seconds, 'beats': beats, 'downbeats': beats[::4], 'bpm': tempo,
            'key': key, 'vocals': [{'start': 0, 'end': seconds, 'prominence': .1}],
            'features': rows, 'sections': [], 'reference': {'source_hash': name}}


def joined(**kw):
    return {'phrase': {'sections': [{'role': 'groove'}, {'role': 'groove'}]}, 'bars': 8, **kw}


class EnergyAndHarmonyTests(unittest.TestCase):
    def test_camelot_wheel_and_distances(self):
        self.assertEqual(camelot('A minor (estimate)'), (8, 'A'))
        self.assertEqual(camelot('C major (estimate)'), (8, 'B'))
        self.assertEqual(camelot('B major (estimate)'), (1, 'B'))
        self.assertEqual(camelot('A♭ minor (estimate)'), (1, 'A'))
        self.assertIsNone(camelot('Unknown'))
        self.assertEqual(harmonic_distance('A minor', 'A minor'), 0.)
        self.assertEqual(harmonic_distance('A minor', 'C major'), .25)
        self.assertEqual(harmonic_distance('A minor', 'E minor'), .25)
        self.assertGreater(harmonic_distance('A minor', 'E♭ minor'), .5)
        self.assertEqual(harmonic_distance('Unknown', 'A minor'), .4)

    def test_relative_energy_uses_level_bass_activity_and_tempo(self):
        quiet = song('quiet', level=.08, bass=.3, activity=.05, tempo=120)
        mid = song('mid', level=.14, bass=.45, activity=.1, tempo=123)
        loud = song('loud', level=.25, bass=.6, activity=.2, tempo=126)
        blank = dict(song('blank'), features=[])
        rows = track_energy([mid, loud, quiet, blank])
        self.assertEqual(rows[1]['energy'], 1.)
        self.assertEqual(rows[2]['energy'], 0.)
        self.assertTrue(0 < rows[0]['energy'] < 1)
        self.assertEqual(rows[3], dict(energy=.5, known=False, components=None))


class RoutingTests(unittest.TestCase):
    def test_blocks_keep_saved_handoffs_and_remap_by_position(self):
        self.assertEqual(blocks(5, {1, 2}), [[0], [1, 2, 3], [4]])
        saved = {'1': {'bars': 8}, '3': {'bars': 4}}
        self.assertEqual(remap([0, 4, 1, 2, 3], saved), {'2': {'bars': 8}})
        self.assertEqual(remap([0, 2, 1, 3, 4], saved), {'3': {'bars': 4}})

    def test_build_goal_rises_and_keeps_the_opener(self):
        songs = [song('opener', level=.12), song('peak', level=.3, activity=.25),
                 song('low', level=.06, activity=.04), song('mid', level=.18, activity=.12)]
        router = Router(songs, {}, 'build')
        order = router.search(1)[0][1]
        self.assertEqual(order[0], 0)
        energies = [router.energy[i]['energy'] for i in order[1:]]
        self.assertEqual(energies, sorted(energies))
        release = Router(songs, {}, 'release').search(1)[0][1]
        self.assertEqual(release[-1], 2)

    def test_saved_pairs_and_repeated_songs_move_together(self):
        a, b, c = song('a', level=.1), song('b', level=.3), song('c', level=.2)
        songs = [a, b, c, a]  # The opener repeats later in the set.
        router = Router(songs, {'2': {'bars': 8}}, 'arc')
        for _, order in router.search(6):
            self.assertEqual(order[0], 0)
            self.assertEqual(order[order.index(2)+1], 3)
            self.assertNotEqual(order[1], 3, 'a repeat should not follow itself when avoidable')

    def test_large_sets_use_bounded_search(self):
        songs = [song(str(i), level=.05+.02*i, tempo=120+i % 5) for i in range(14)]
        original = fullset.STATE_CAP
        fullset.STATE_CAP = 300
        try:
            routes = Router(songs, {}, 'build').search(3)
        finally:
            fullset.STATE_CAP = original
        self.assertEqual(len(routes), 3)
        for _, order in routes:
            self.assertEqual(sorted(order), list(range(14)))

    def test_proposal_is_checked_with_the_continuous_planner(self):
        songs = [song('opener', level=.12), song('peak', level=.3, activity=.25),
                 song('low', level=.06, activity=.04)]
        proposal = propose_order(songs, {}, 'build')
        self.assertTrue(proposal['verified'])
        self.assertEqual(proposal['order'], [0, 2, 1])
        self.assertTrue(proposal['changed'])
        self.assertLessEqual(proposal['fit']['suggested'], proposal['fit']['current'])
        self.assertEqual([row['index'] for row in proposal['predicted']], [0, 2, 1])
        self.assertTrue(any(route.get('verified') for route in proposal['routes']))

    def test_a_pair_the_planner_cannot_join_is_excluded_before_the_next_check(self):
        songs = [song('opener', level=.12), song('peak', level=.3, activity=.25),
                 song('low', level=.06, activity=.04), song('mid', level=.18, activity=.12)]
        real = fullset.joint_plan
        def planner(route, edits, engine):
            ids = [e['id'] for e in route]
            if ids[:2] == ['opener', 'low']:
                raise ValueError('Transition 1 has no remaining continuous V2 placement.')
            return real(route, edits, engine=engine)
        with mock.patch.object(fullset, 'joint_plan', planner):
            proposal = propose_order(songs, {}, 'build')
        self.assertTrue(proposal['verified'])
        self.assertEqual(proposal['excluded_pairs'], [[0, 2]])
        self.assertNotEqual(proposal['order'][:2], [0, 2])
        failed = [r for r in proposal['routes'] if r['verified'] is False]
        self.assertEqual(failed[0]['failed_pair'], [0, 2])

    def test_pairs_without_a_placement_are_excluded_before_planning(self):
        songs = [song('opener', level=.12), song('peak', level=.3, activity=.25),
                 song('low', level=.06, activity=.04), song('mid', level=.18, activity=.12)]
        real = fullset.candidates
        def pairs(a, b, edit=None, *, expand=False):
            return [] if (a['id'], b['id']) == ('opener', 'low') else real(a, b, edit, expand=expand)
        with mock.patch.object(fullset, 'candidates', pairs):
            proposal = propose_order(songs, {}, 'build')
        self.assertTrue(proposal['verified'])
        self.assertIn([0, 2], proposal['excluded_pairs'])
        self.assertNotEqual(proposal['order'][:2], [0, 2])
        skipped = [r for r in proposal['routes'] if r.get('failed_pair') == [0, 2]]
        self.assertTrue(skipped and all(r['cost'] is None for r in skipped))

    def test_a_song_without_any_entrance_is_named(self):
        songs = [song('opener', level=.12), song('peak', level=.3), song('low', level=.06), song('mid', level=.18)]
        real = fullset.candidates
        def pairs(a, b, edit=None, *, expand=False):
            return [] if b['id'] == 'low' else real(a, b, edit, expand=expand)
        with mock.patch.object(fullset, 'candidates', pairs):
            proposal = propose_order(songs, {}, 'arc')
        self.assertFalse(proposal['verified'])
        self.assertIsNone(proposal['order'])
        self.assertEqual(proposal['isolated'], dict(no_entrance=[2], no_exit=[]))

    def test_a_failing_saved_transition_stops_the_search(self):
        songs = [song('a'), song('b'), song('c'), song('d')]
        calls = []
        def planner(route, edits, engine):
            calls.append(route)
            raise ValueError('Transition 1 needs grid/cue correction')
        with mock.patch.object(fullset, 'joint_plan', planner):
            proposal = propose_order(songs, {'0': {'bars': 8}}, 'arc')
        self.assertFalse(proposal['verified'])
        self.assertIsNone(proposal['order'])
        self.assertEqual(len(calls), 1)

    def test_two_songs_and_fully_locked_sets_are_left_alone(self):
        songs = [song('a'), song('b')]
        self.assertEqual(propose_order(songs, {}, 'arc')['order'], [0, 1])
        locked = propose_order([song('a'), song('b'), song('c')], {'0': {}, '1': {}}, 'arc')
        self.assertEqual(locked['order'], [0, 1, 2])
        self.assertFalse(locked['changed'])
        with self.assertRaises(ValueError):
            propose_order(songs, {}, 'loudest')


class TechniqueVarietyTests(unittest.TestCase):
    def test_single_join_choice_is_unchanged(self):
        options = {'exchange': 'x', 'progressive': 'p'}
        self.assertEqual(choose(joined(), options), 'exchange')
        self.assertEqual(choose(joined(bars=16), options), 'progressive')

    def test_repeat_penalty_rotates_only_among_eligible_techniques(self):
        options = {'exchange': 'x', 'progressive': 'p'}
        self.assertEqual(choose(joined(), options, ('exchange',)), 'progressive')
        self.assertEqual(choose(joined(), {'exchange': 'x'}, ('exchange',)), 'exchange')
        self.assertEqual(choose(joined(), options, ('exchange', 'progressive')), 'exchange')
        self.assertEqual(choose(joined(), {**options, 'vocal': 'v'}, ('vocal',)), 'vocal')

    def test_perform_records_variety_and_respects_manual_choice(self):
        def join():
            beats = np.arange(0, 33, .5).tolist()
            return dict(joined(), id='x', duration=32., output_beats=beats,
                        phrase={'sections': [{'role': 'groove'}, {'role': 'groove'}], 'bar': 4},
                        technique_options={'exchange': 'x', 'progressive': 'p'}, automation=automation('blend'))
        varied = join(); perform(varied, None, history=('exchange',))
        self.assertEqual(varied['technique']['applied'], 'progressive')
        self.assertEqual(varied['technique']['set_variety']['preferred'], 'exchange')
        manual = join(); perform(manual, 'exchange', history=('exchange',))
        self.assertEqual(manual['technique']['applied'], 'exchange')
        self.assertNotIn('set_variety', manual['technique'])
        alone = join(); perform(alone, None)
        self.assertNotIn('set_variety', alone['technique'])


class ArrangeApiTests(unittest.TestCase):
    def test_arrange_remaps_saved_transitions_and_goal_is_validated(self):
        with tempfile.TemporaryDirectory() as root:
            settings = Settings(data_root=Path(root), min_free_bytes=0)
            workflow = Workflow(settings)
            with workflow.db.connection() as c:
                for name in 'abc':
                    path = Path(root)/(name+'.wav')
                    path.write_bytes(name.encode()*20)
                    c.execute('INSERT INTO tracks(id,content_hash,original_name,storage_name,metadata_json) VALUES (?,?,?,?,?)',
                              (name, sha256(path), name+'.wav', 'external:'+name, json.dumps({'external_path': str(path)})))
            client = TestClient(create_app(settings), base_url='http://localhost')
            base = '/api/v1/mix-projects'
            self.assertIn('build', client.get(base).json()['energy_goals'])
            ids = {t['name']: t['id'] for t in client.get(base).json()['library']}
            a, b, c = (ids[n+'.wav'] for n in 'abc')
            project = client.post(base, json={'track_ids': [a, b, c, a]}).json()
            url = base+'/'+project['id']
            saved = client.post(url+'/transition', json=dict(index=1, expected_revision=1, settings={'bars': 8})).json()
            self.assertEqual(saved['transitions'], {'1': {'bars': 8}})
            self.assertEqual(client.post(url+'/arrange', json={'expected_revision': 2, 'order': [0, 1, 1, 2]}).status_code, 422)
            moved = client.post(url+'/arrange', json={'expected_revision': 2, 'order': [0, 3, 1, 2]}).json()
            self.assertEqual([s['id'] for s in moved['sources']], [a, a, b, c])
            self.assertEqual(moved['transitions'], {'2': {'bars': 8}})
            self.assertEqual(client.post(url+'/reorder', json={'expected_revision': 3, 'energy_goal': 'loud'}).status_code, 422)
            self.assertEqual(client.post(url+'/auto', json={'expected_revision': 3, 'energy_goal': 'build'}).status_code, 422)
            job = client.post(url+'/reorder', json={'expected_revision': 3, 'energy_goal': 'build'}).json()
            self.assertEqual(workflow.job(job['id'], internal=True)['payload']['energy_goal'], 'build')


if __name__ == '__main__':
    unittest.main()
