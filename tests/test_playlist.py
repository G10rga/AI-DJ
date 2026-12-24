"""Playlist geometry, independent timing and revision fencing."""
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.playlist.planner import (
    PRESETS, automation, candidates, corrected_grid, costs, joint_plan,
    trajectory, validate_automation,
)
from backend.app.playlist.validation import compare_markers, map_source_markers
from backend.app.playlist.store import Projects
from backend.app.web import create_app
from backend.app.workflow import Workflow
from scripts.setup_timeline import sha256


def evidence(index, tempo=120, seconds=23, prominence=.7):
    beats = np.arange(.15, seconds, 60/tempo).tolist()
    return {'id':str(index), 'duration':seconds, 'beats':beats, 'downbeats':beats[::4],
            'bpm':tempo, 'vocals':[{'start':0, 'end':seconds, 'prominence':prominence}],
            'features':[], 'sections':[]}


class PlaylistTests(unittest.TestCase):
    def test_dip_prefers_incoming_audio_that_can_carry_the_handoff(self):
        a, b = [evidence(i, seconds=60) for i in range(2)]
        for track in (a, b):
            track['features'] = [
                {'start': start, 'end': end, 'rms': .2}
                for start, end in zip(track['beats'], track['beats'][1:])
            ]
        for row in a['features']:
            if 48.15 <= row['start'] < 52.15:
                row['rms'] = .15
        for row in b['features']:
            if row['start'] < 4.15:
                row['rms'] = .005
        choices = {'bars': 2, 'preset': 'blend', 'a_cue': 48.15}
        quiet = candidates(a, b, dict(choices, b_cue=.15))[0]
        ready = candidates(a, b, dict(choices, b_cue=6.15))[0]
        self.assertLess(ready['scores']['energy'], quiet['scores']['energy'])
        self.assertLess(ready['cost'], quiet['cost'])
        flat = candidates(a, b, dict(choices, a_cue=52.15, b_cue=6.15))[0]
        self.assertLess(ready['scores']['energy'], flat['scores']['energy'])
        self.assertAlmostEqual(ready['a_cue'], 48.15)
        self.assertAlmostEqual(ready['b_cue'], 6.15)
        for track in (a, b):
            track['features'] = []
        self.assertEqual(costs(a, b, ready)['energy'], 0.)

    def test_candidate_pool_offers_distinct_entry_curves(self):
        a, b = [evidence(i, seconds=60) for i in range(2)]
        choices = candidates(a, b, {'bars': 2, 'a_cue': 48.15, 'b_cue': 6.15})
        self.assertEqual({choice['preset'] for choice in choices}, set(PRESETS)-{'long-eq-blend'})
        self.assertEqual(len({choice['geometry_id'] for choice in choices}), 1)
        curves = {}
        for preset in ('early-entry', 'blend', 'late-entry', 'phrase-handoff'):
            incoming = validate_automation(automation(preset))['b']['gain']
            curves[preset] = np.interp(.25, *np.asarray(incoming).T)
        self.assertGreater(curves['early-entry'], curves['blend'])
        self.assertGreater(curves['blend'], curves['late-entry'])
        self.assertGreater(curves['blend'], curves['phrase-handoff'])
        phrase = automation('phrase-handoff')['b']['gain']
        late = automation('late-entry')['b']['gain']
        self.assertGreater(np.interp(.67, *np.asarray(phrase).T), np.interp(.67, *np.asarray(late).T))

    def test_adaptive_swaps_try_downbeats_and_rank_the_bass_handoff(self):
        a, b = [evidence(i, seconds=110) for i in range(2)]
        for track in (a, b):
            track['features'] = [
                {'start': start, 'end': end, 'rms': .2,
                 'bass_rms': .1 if track is a or 16.15 <= start < 16.65 else .01}
                for start, end in zip(track['beats'], track['beats'][1:])
            ]
        edits = {'bars': 8, 'a_cue': 88.15, 'b_cue': 8.15}
        choices = candidates(a, b, dict(edits, preset='bass-swap'))
        self.assertEqual({c['handoff_beat'] for c in choices}, {12, 16, 20})
        self.assertEqual(choices[0]['handoff_beat'], 16)
        for choice in choices:
            auto = validate_automation(choice['automation'])
            start, end = [point[0] for point in auto['a']['low'][1:3]]
            self.assertAlmostEqual((start+end)/2, choice['output_beats'][choice['handoff_beat']]/choice['duration'])
        long_blend = candidates(a, b, dict(edits, preset='long-eq-blend'))[0]
        self.assertLess(long_blend['automation']['b']['mid'][0][1], 0)
        drop = candidates(a, b, dict(edits, bars=2, preset='drop-swap'))[0]
        self.assertEqual(drop['handoff_beat'], 4)
        self.assertEqual(candidates(a, b, dict(edits, bars=2, preset='drop-swap', vocal_ending=91)), [])

    def test_beat_ranking_prefers_matching_bass_accents_and_local_tempo(self):
        a, b = [evidence(i, seconds=60) for i in range(2)]
        for track in (a, b):
            track['features'] = [
                {'start': start, 'end': end, 'rms': .2,
                 'bass_rms': (.18, .05, .12, .04)[index % 4]}
                for index, (start, end) in enumerate(zip(track['beats'], track['beats'][1:]))
            ]
        edits = {'bars': 2, 'preset': 'blend', 'a_cue': 48.15}
        aligned = candidates(a, b, dict(edits, b_cue=6.15))[0]
        offset = candidates(a, b, dict(edits, b_cue=6.65))[0]
        self.assertEqual(aligned['scores']['rhythm'], 0.)
        self.assertLess(aligned['scores']['rhythm'], offset['scores']['rhythm'])
        self.assertLess(aligned['cost'], offset['cost'])
        for row in b['features']:
            row['bass_rms'] = .1
        flat = costs(a, b, aligned)['rhythm']
        self.assertGreater(flat, aligned['scores']['rhythm'])
        b['features'] = []
        self.assertEqual(costs(a, b, aligned)['rhythm'], flat)
        drifted = dict(aligned)
        drifted['b_beats'] = (np.asarray(aligned['b_beats']) +
                              np.linspace(0, .4, len(aligned['b_beats']))**2).tolist()
        self.assertGreater(costs(a, b, drifted)['rhythm'], costs(a, b, aligned)['rhythm'])

    def test_whole_playlist_search_keeps_viable_continuity_from_being_pruned(self):
        a, b, c = [evidence(i, seconds=60) for i in range(3)]
        late = candidates(a, b, {'bars': 2, 'b_cue': 10.15})[0]
        early = candidates(a, b, {'bars': 2, 'b_cue': .15})[0]
        next_join = candidates(b, c, {'bars': 2, 'a_cue': 8.15, 'b_cue': .15})[0]
        crowded_pool = [dict(late, id=f'decoy-{i}', cost=0.) for i in range(25)]
        pools = {(0, False): [*crowded_pool, early], (1, False): [next_join]}
        self.assertEqual(joint_plan([a, b, c], pools=pools)['joins'][0]['id'], early['id'])

    def test_rejected_geometry_tries_remaining_primary_window_first(self):
        a, b = evidence(0, seconds=60), evidence(1, seconds=60)
        primary = candidates(a, b)
        cheaper_expanded = {**primary[0], 'expanded': True, 'geometry_id': 'expanded', 'cost': 0.}
        pools = {(0, False): primary, (0, True): [cheaper_expanded]}
        chosen = joint_plan([a, b], excluded={0: {primary[0]['geometry_id']}}, pools=pools)['joins'][0]
        self.assertFalse(chosen['expanded'])
        self.assertNotEqual(chosen['geometry_id'], primary[0]['geometry_id'])

    def test_markers_from_extra_original_context_do_not_pile_up_on_cues(self):
        mapping = [[10, 0], [11, 1.2], [12, 2.5], [13, 3.9]]
        mapped = map_source_markers([8, 9, 10, 10.5, 11, 12, 13, 14, 15], mapping)
        np.testing.assert_allclose(mapped, [0, .6, 1.2, 2.5, 3.9])

    def test_five_and_thirty_song_geometry(self):
        for count in (5, 30):
            plan = joint_plan([evidence(i, 109+i%15*2) for i in range(count)])
            self.assertEqual(len(plan['tracks']), count)
            self.assertEqual(len(plan['joins']), count-1)
            self.assertEqual(plan['tracks'][0]['source_in'], 0)
            self.assertEqual(plan['tracks'][-1]['source_out'], 23)
            for index in range(1, count-1):
                middle = plan['tracks'][index]
                a, b = plan['joins'][index-1]['b_end'], plan['joins'][index]['a_cue']
                anchors = np.array(middle['map'])
                self.assertGreater(b, a)
                local = np.interp([a,b], *anchors.T)
                self.assertAlmostEqual(local[1]-local[0], b-a)

    def test_ramp_evaluates_against_variable_map_and_flags_rhythm_errors(self):
        outgoing = np.r_[0., np.cumsum(np.linspace(.48,.52,24))]
        incoming = np.r_[0., np.cumsum(np.linspace(.59,.62,24))]
        clock = trajectory(outgoing, incoming)
        self.assertLess(np.diff(clock)[0], np.diff(clock)[-1])
        self.assertEqual(compare_markers(clock, clock+.01)['status'], 'aligned')
        self.assertEqual(compare_markers(clock, clock+.14)['status'], 'mismatch')
        self.assertEqual(compare_markers(clock, clock[::2])['status'], 'mismatch')
        self.assertEqual(compare_markers(clock, [])['status'], 'uncertain')
        self.assertEqual(compare_markers(clock[::4], clock[1::4])['status'], 'mismatch')
        self.assertEqual(compare_markers(clock[:9:4], clock[4:9:4])['status'], 'aligned')
        bars = np.arange(0, 12, 2)
        observed = np.arange(0, 11)
        self.assertEqual(compare_markers(bars, observed, downbeats=True)['status'], 'uncertain')
        self.assertEqual(compare_markers(bars, observed, downbeats=True, human_phase=True)['status'], 'aligned')

    def test_corrected_local_anchor_and_vocal_end(self):
        t = {'beats':{'times':[]}, 'downbeats':{'times':[]}, 'duration_seconds':30}
        beats, downs = corrected_grid(t, {'bpm':120,'first_downbeat':.1,'bar_phase':1,'anchors':[[0,.1],[20,10.4]]})
        self.assertAlmostEqual(beats[20],10.4)
        self.assertAlmostEqual(downs[0],beats[1])
        plan = joint_plan([evidence(0,seconds=40),evidence(1,seconds=40)],
                          {'0':{'bars':4,'vocal_ending':33}})
        join = plan['joins'][0]
        self.assertGreater(join['a_end'],35)
        hold = np.interp(33,join['a_beats'],join['output_beats'])/join['duration']
        self.assertAlmostEqual(np.interp(hold,*np.array(join['automation']['a']['gain']).T),1)

    def test_short_tracks_cannot_invent_bars_and_large_changes_warn(self):
        with self.assertRaisesRegex(ValueError, 'needs grid/cue correction'):
            joint_plan([evidence(0, seconds=3),evidence(1, seconds=3)])
        a, b = evidence(0, tempo=94, seconds=40), evidence(1, tempo=150, seconds=40)
        plan = joint_plan([a,b], {'0':{'bars':2}})
        self.assertTrue(plan['joins'][0]['warnings'])
        self.assertGreater(plan['joins'][0]['scores']['vocal_collision'], 0)

    def test_api_and_stale_or_cancelled_job_cannot_publish(self):
        with tempfile.TemporaryDirectory() as root:
            settings = Settings(data_root=Path(root), min_free_bytes=0)
            workflow = Workflow(settings)
            path = Path(root)/'a.wav'
            path.write_bytes(b'audio fixture')
            with workflow.db.connection() as c:
                c.execute('INSERT INTO tracks(id,content_hash,original_name,storage_name,metadata_json) VALUES (?,?,?,?,?)',
                          ('a',sha256(path),'a.wav','external:a',json.dumps({'external_path':str(path)})))
            client = TestClient(create_app(settings), base_url='http://localhost')
            base = '/api/v1/mix-projects'
            track = client.get(base).json()['library'][0]['id']
            project = client.post(base,json={'track_ids':[track,track]}).json()
            self.assertEqual(project['engine'], 'classic')
            v2 = client.post(base,json={'track_ids':[track,track], 'engine':'v2'}).json()
            self.assertEqual(client.get(base+'/'+v2['id']).json()['engine'], 'v2')
            self.assertEqual(client.post(base,json={'track_ids':[track], 'engine':'other'}).status_code,422)
            catalog = client.get(base).json()['techniques']
            self.assertIn('percussion', catalog['v2-stems'])
            self.assertNotIn('percussion', catalog['v2'])
            edit = dict(index=0, expected_revision=1, settings=dict(technique='progressive'))
            self.assertEqual(client.post(base+'/'+project['id']+'/transition', json=edit).status_code, 422)
            transition = base+'/'+v2['id']+'/transition'
            saved = client.post(transition, json=edit).json()
            self.assertEqual(saved['transitions']['0'], edit['settings'])
            edit.update(expected_revision=2, settings=dict(technique='percussion'))
            self.assertEqual(client.post(transition, json=edit).status_code, 422)
            url = base+'/'+project['id']
            original = client.get(url+'/source/0?revision=1', headers={'Range':'bytes=0-4'})
            self.assertEqual(original.status_code,206)
            self.assertEqual(original.content,b'audio')
            stale = client.post(url+'/auto',json={'expected_revision':1}).json()
            self.assertEqual(workflow.claim('test')['id'],stale['id'])
            self.assertEqual(client.patch(url,json={'expected_revision':1,'name':'Revised'}).status_code,200)
            self.assertEqual(client.post(url+'/export',json={'expected_revision':1}).status_code,409)
            workflow.finish(stale['id'],'test','succeeded',{'status':'validated','audio_url':'fake'})
            self.assertEqual(workflow.job(stale['id'])['status'],'interrupted')
            latest = client.post(url+'/auto',json={'expected_revision':2}).json()
            self.assertEqual(workflow.claim('test')['id'],latest['id'])
            client.post(url+'/cancel',json={'expected_revision':2,'job_id':latest['id']})
            workflow.finish(latest['id'],'test','succeeded',{'status':'validated','audio_url':'fake'})
            self.assertEqual(workflow.job(latest['id'])['status'],'cancelled')
            self.assertIsNone(Projects(workflow).get(project['id'])['playable'])
