"""Leased playlist work with ranked retries and immutable revision-pinned results."""
import json
from .planner import joint_plan, digest
from .evidence import cached_evidence
from .render import warp, timing, artifacts, mix, RATE, VERSION as RENDERER
from .store import Projects
from ..config import PROJECT_ROOT
from ..improved_transitions import records_for_sources
from scripts.setup_timeline import sha256


class Unmixable(ValueError):
    """V2 has no transition for this pair that passes its own checks."""


def execute(workflow, job, owner, progress):
    payload = job['payload']; project = payload['snapshot']; settings = workflow.settings
    store = Projects(workflow); sources = project['sources']
    work = settings.data_root/'tmp'/('workflow-'+job['id']); work.mkdir(parents=True, exist_ok=True)
    studio = payload.get('pipeline') == 'v2-studio-1'
    def live():
        return workflow.live(job['id'], owner) and (studio or store.get(project['id'], internal=True)['revision'] == project['revision'])
    def check():
        if not live(): raise ValueError('Project changed or job was cancelled; this result cannot publish')
    evidences = []
    for i, source in enumerate(sources):
        check(); progress(f'Analyzing {i+1}/{len(sources)}: {source["name"]}', .05+.30*i/len(sources))
        record = records_for_sources([source], settings, live=live)[0]
        try:
            evidences.append(cached_evidence(source, record, project['grids'].get(source['content_hash']), settings))
        except ValueError as exc:
            if len(sources) == 1 and str(exc).startswith('Beat grid needs correction'):
                t = record['effective']
                reference = {'source_hash':source['content_hash'], 'timeline_id':record['timeline_id'],
                             'revision':record['revision'], 'config':t['config']}
                evidences.append({'id':digest(reference), 'reference':reference, 'duration':t['duration_seconds'],
                                  'beats':[], 'downbeats':[], 'bpm':None, 'key':'Unknown',
                                  'waveform':t.get('features',[])})
                continue
            return {'status': 'needs_review', 'reason': f'{source["name"]}: {exc}',
                    'evidence': evidences, 'project_revision': project['revision']}
    engine = project.get('engine', 'classic')
    if engine in ('v2', 'v2-stems'):
        from .musical import analyze
        progress('Mapping vocal phrases, song sections and recurring bars', .36)
        for track in evidences:
            if track['beats']:
                track['music'] = analyze(track)
    if payload['action'] == 'reorder':
        from .fullset import propose_order
        # Reference cue rankings are pair-specific; routes are verified with the standard planner.
        proposal = propose_order(evidences, project['transitions'], payload.get('energy_goal', 'arc'),
                                 engine=engine, progress=progress, check=check)
        check()
        return {**proposal, 'status': 'reorder_proposal',
                'track_ids': [sources[i]['id'] for i in proposal['order']] if proposal['order'] else None,
                'project_revision': project['revision'], 'evidence': evidences}
    tips = None
    if project.get('ranker') and len(sources) > 1:
        from .learning import recommendations
        progress('Predicting DJ cues from the selected reference snapshot', .37)
        tips = recommendations(workflow, project['ranker'], sources, evidences, check)
    failed_windows = {}
    excluded = {}; diagnostic = {}; attempts = []; pools = {}; plan = None; audit = None
    # Retry failed joins independently; every attempt replans the whole playlist to preserve continuity.
    maximum = max(1, 1+2*(len(sources)-1))
    for attempt in range(maximum):
        check(); progress('Ranking continuous playlist transitions', .38)
        try:
            candidate_plan = joint_plan(evidences, project['transitions'], excluded, pools, diagnostic,
                                        engine=engine, failed_windows=failed_windows, reference_tips=tips)
        except ValueError as exc:
            if plan is not None:
                break
            return {'status': 'needs_review', 'reason': str(exc), 'attempts': attempts, 'evidence': evidences,
                    'plan': plan, 'project_revision': project['revision']}
        if plan and engine == 'v2-stems':
            for path in paths:
                if path.parent.parent == work and path.name == 'deck.wav':
                    path.unlink(missing_ok=True)
        plan = candidate_plan
        estimated_bytes = int((sum(t['duration'] for t in plan['tracks']) + 4*plan['duration'])*RATE*8)
        if engine in ('v2', 'v2-stems'):
            estimated_bytes += int(plan['duration']*RATE*8)  # Rollback copy during a repair.
        if engine == 'v2-stems':
            estimated_bytes += int((sum(t['duration'] for t in plan['tracks']) +
                                   8*sum(j['duration'] for j in plan['joins']))*RATE*8)
        workflow.storage.require_space(estimated_bytes, settings.min_free_bytes)
        paths = []
        for i, track in enumerate(plan['tracks']):
            check(); progress(f'Preparing continuous audio {i+1}/{len(sources)} (attempt {attempt+1})', .4+.25*i/len(sources))
            paths.append(warp(sources[i], track, settings, live))
        if engine == 'v2-stems':
            from .stems import prepare
            check()
            progress('Separating drums, bass, instruments and vocals', .67)
            paths = prepare(plan, paths, settings, work, live)
        check(); progress('Checking original and prepared beats against tempo ramps', .7)
        audit = timing(plan, paths, sources, settings, work)
        mixed = None
        if engine in ('v2', 'v2-stems') and audit['status'] == 'aligned' and plan['joins']:
            from .quality import evaluate
            check()
            progress('Checking bass, vocals, timing and energy in the rendered mix', .76)
            plan, mixed, audit = evaluate(plan, paths, settings, work, live, audit, evidences)
        failed = [j['join'] for j in audit['joins'] if j['status'] != 'aligned']
        with (work/'attempts.jsonl').open('a', encoding='utf-8') as log:
            log.write(json.dumps({'attempt':attempt+1, 'revision':project['revision'],
                                  'plan_id':plan['id'], 'joins':audit['joins']}, allow_nan=False)+'\n')
        for j, join in enumerate(plan['joins']):
            if not any(a['join'] == j and a['candidate_id'] == join['id'] for a in attempts):
                attempts.append({'join': j, 'candidate_id': join['id'], 'scores': join['scores'],
                                 'cost': join['cost'], 'validation': audit['joins'][j]})
        if not failed: break
        retry = False
        for index in failed:
            if index in diagnostic:
                continue
            geometry = plan['joins'][index]['geometry_id']
            if engine in ('v2', 'v2-stems'):
                from .v2 import remember_failures
                remember_failures(failed_windows, plan['joins'][index], audit['joins'][index])
            tried = excluded.setdefault(index, set())
            tried.add(geometry)
            if len(tried) >= 3:
                diagnostic[index] = geometry
            else:
                retry = True
        if not retry: break
    check()
    validated = audit['status'] == 'aligned'
    if studio:
        if audit['status'] == 'uncertain' and payload.get('unverified') is True:
            # For listening only: the same unrepaired draft a playlist would offer for review.
            progress('Rendering the draft for listening', .76)
            mixed = mix(plan, paths, settings, work, live)
        elif not validated:
            raise Unmixable('A candidate failed timing or quality checks. Try another pair.')
        return dict(plan=plan, audit=audit, mixed=mixed)
    exporting = validated and payload['action'] in ('auto', 'export')
    draft = not validated and payload['action'] == 'auto'
    stage = 'Preparing editable previews'
    if exporting:
        stage = 'Mixing and encoding full playlist'
    elif draft:
        stage = 'Rendering full draft for review'
    progress(stage, .82)
    directory = settings.data_root/'renders'/('playlist-'+job['id'])
    rendered = artifacts(plan, paths, sources, settings, work, directory, export=exporting, live=live, draft=draft, mixed=mixed)
    if engine == 'v2-stems':
        for path in paths:
            if path.parent.parent == work and path.name == 'deck.wav':
                path.unlink(missing_ok=True)
    if mixed is not None and not (exporting or draft):
        for scratch in ('input.f32', 'output.f32', 'mix.f32', 'mix.wav'):
            (work/scratch).unlink(missing_ok=True)
    plan['geometry_id'] = plan.pop('id')
    plan['renderer_version'] = RENDERER
    plan['dsp_sha256'] = sha256(PROJECT_ROOT/'backend/app/web_assets/playlist-dsp.wasm')
    plan['validation'] = {**audit, 'encoding': rendered['encoded_timing']}
    plan['id'] = digest(plan)
    base = f'/api/v1/mix-projects/{project["id"]}/jobs/{job["id"]}/media/'
    for preview in rendered['previews']:
        for track in preview['tracks']: track['url'] = base+track['name']
    check()
    reason = None
    if audit['status'] == 'quality':
        problems = [f"Transition {row['join']+1} - "+', '.join(issue['kind'] for issue in row['quality']['issues'])
                    for row in audit['joins'] if row['status'] == 'quality']
        reason = '. '.join(problems)+'. Review the preview or adjust the cues.'
    elif audit['status'] == 'levels':
        reason = 'Check transition levels in the preview or adjust the cues.'
    elif not validated:
        reason = 'Available ranked candidates could not resolve rhythm evidence. Correct the beat grid before exporting.'
    return {**rendered, 'status': ('validated' if exporting else 'preview_ready') if validated else 'needs_review',
            'reason': reason,
            'plan': plan, 'attempts': attempts, 'evidence': evidences, 'project_revision': project['revision'],
            'audio_url': base+'mix.mp3' if exporting else None,
            'draft_audio_url': base+'draft.mp3' if draft else None,
            'wav_url': base+'mix.wav' if exporting else None,
            'listening_accepted': None}
