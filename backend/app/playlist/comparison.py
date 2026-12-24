"""Compare a validated two-track playlist transition with the same cues and a plain fade."""
from pathlib import Path

import numpy as np
import soundfile as sf

from scripts.setup_timeline import sha256
from .planner import automation, digest
from .render import RATE, apply_dsp, loudness, normalize, run_audio
from .store import Projects


PIPELINE = 'playlist-comparison-1'


def playlist_result(workflow, identity):
    if not isinstance(identity, str):
        raise ValueError('Choose a validated playlist job')
    job = workflow.job(identity, internal=True)
    result = job['result'] or {}
    plan = result.get('plan') or {}
    if plan.get('separation'):
        raise ValueError('Four-stem decks cannot serve as a plain stereo comparison baseline')
    if (job['kind'] != 'playlist' or job['status'] != 'succeeded'
            or plan.get('validation', {}).get('status') != 'aligned'
            or len(result.get('previews', [])) != 1 or len(plan.get('joins', [])) != 1):
        raise ValueError('Choose a validated two-track playlist job')
    return job['payload'], result


def enqueue(workflow, identity, recipe=None):
    payload, result = playlist_result(workflow, identity)
    preview = result['previews'][0]
    if recipe not in (None, 'bass-swap'):
        raise ValueError('Choose the saved recipe or a bass swap')
    if recipe is None and all(track['segments'][0]['curves'] == automation('blend')[side]
           for side, track in zip(('a', 'b'), preview['tracks'])):
        raise ValueError('The saved recipe is already a plain crossfade')
    return workflow.enqueue('pair_audition', {
        'pipeline': PIPELINE, 'sources': payload['sources'],
        'playlist_job_id': identity, 'playlist_plan_id': result['plan']['id'], 'recipe': recipe,
    })


def generate(workflow, job, owner, progress):
    payload = job['payload']
    source, result = playlist_result(workflow, payload['playlist_job_id'])
    plan = result['plan']
    if plan['id'] != payload['playlist_plan_id']:
        raise ValueError('Playlist plan changed')
    preview = result['previews'][0]
    join = plan['joins'][0]
    handoff = (join['output_beats'][join['handoff_beat']]
               if 'handoff_beat' in join else join['duration']/2)
    settings = workflow.settings
    work = settings.data_root/'tmp'/('workflow-'+job['id'])
    projects = Projects(workflow)
    tracks = [
        projects.media(source['project_id'], payload['playlist_job_id'], track['name'])
        for track in preview['tracks']
    ]
    recipe_override = payload.get('recipe')
    override_curves = None
    if recipe_override:
        beat = join.get('handoff_beat', join['bars']//2*4)
        grid = join['output_beats']
        handoff = grid[beat]
        radius = min(grid[beat]-grid[beat-1], grid[beat+1]-grid[beat])/2
        override_curves = automation(recipe_override, handoff/join['duration'], radius/join['duration'])
    normalized = []
    for slot, recipe in (('a', recipe_override or join['preset']), ('b', 'plain_crossfade')):
        if not workflow.live(job['id'], owner):
            raise ValueError('Comparison cancelled')
        progress(f'Preparing {recipe} from the same beat map', .25 if slot == 'a' else .55)
        layers = []
        for path, track, side in zip(tracks, preview['tracks'], ('a', 'b')):
            if slot == 'a' and override_curves is None:
                segments = track['segments']
            else:
                curves = override_curves if slot == 'a' else automation('blend')
                segments = [{
                    'start': preview['overlap_start'], 'end': preview['overlap_end'],
                    'curves': curves[side],
                }]
            target = work/f'layer-{side}.wav'
            apply_dsp(path, target, segments, work, settings)
            layers.append(sf.read(target, dtype='float32', always_2d=True)[0])
        raw = work/'comparison-raw.wav'
        sf.write(raw, np.add(*layers), RATE, subtype='FLOAT')
        output = work/f'comparison-{slot}.wav'
        normalize(raw, output, settings)
        level = float(loudness(output, settings)['input_i'])
        normalized.append((slot, recipe, output, level))
    target_level = min(item[3] for item in normalized)
    alternatives = []
    for slot, recipe, audio, level in normalized:
        output = settings.data_root/'renders'/f'playlist-comparison-{job["id"]}-{slot}.mp3'
        run_audio([settings.ffmpeg, '-v', 'error', '-nostdin', '-y', '-i', str(audio),
                   '-af', f'volume={target_level-level:.2f}dB', '-c:a', 'libmp3lame',
                   '-b:a', '320k', str(output)])
        meters = loudness(output, settings)
        alternatives.append({
            'recipe': recipe, 'storage_name': output.name, 'audio_hash': sha256(output),
            'candidate_id': (join['id'] if slot == 'a' and not recipe_override
                             else digest([plan['id'], recipe, override_curves if slot == 'a' else None])),
            'handoff_seconds': preview['overlap_start']+handoff,
            'overlap_seconds': join['duration'], 'duration_seconds': preview['duration'],
            'loudness': {'integrated_lufs': float(meters['input_i']),
                         'true_peak_dbfs': float(meters['input_tp'])},
        })
    first, second = (alt['loudness']['integrated_lufs'] for alt in alternatives)
    if abs(first-second) > .3 or any(alt['loudness']['true_peak_dbfs'] > -1 for alt in alternatives):
        raise ValueError('Encoded alternatives failed loudness matching or peak checks')
    if not workflow.live(job['id'], owner):
        raise ValueError('Comparison cancelled before publication')
    return {'alternatives': alternatives, 'source_hashes': [s['content_hash'] for s in source['sources']],
            'playlist_plan_id': plan['id'], 'preference_learning_eligible': False}
