"""Learn from reviewed DJ transitions: measure stems, then fit handoff preferences.

Only completed, included human reviews are used. Measurements are automatic estimates
stored beside the review they describe. They never change it.
"""
from collections import Counter
import json
from pathlib import Path

from scripts.setup_timeline import sha256
from . import cues
from .dj_stems import ORIGIN, VERSION, analyze_transition, at, current, decision_hash, implementation
from .planner import digest

MODEL = 'dj-handoff-model-1'
WEIGHT = .12
SIDES = dict(exit=0, entry=1)


def snapshot(workflow, draft_id):
    """Pin reviews, sources and playback speeds at request time."""
    exported = workflow.training_snapshot(draft_id)
    tracks = {t['position']: t for t in workflow.reviews.batch(draft_id)['tracks']}
    for example in exported['examples']:
        example['scales'] = [float((tracks[p].get('mapping') or {}).get('scale') or 1.) for p in example['source_positions']]
    imported = workflow.reviews.references.get(exported['reference_id'])['import']['recording']
    exported['recording'] = imported['path']
    return exported


def measurement(example, recording, recording_hash, tracks, settings, work):
    """Cached per exact review, recording, evidence and implementation."""
    key = digest([VERSION, implementation(), decision_hash(example['decision']), recording_hash, example['scales'],
                  [s['content_hash'] for s in example['sources']], [t['id'] for t in tracks]])
    folder = settings.data_root/'cache/dj-stems'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/(key+'.json')
    if path.is_file():
        result = json.loads(path.read_text(encoding='utf-8'))
    else:
        result = analyze_transition(recording, example['sources'], example['decision'], example['scales'], tracks, settings, work)
        staged = path.with_suffix('.tmp')
        staged.write_text(json.dumps(result, allow_nan=False), encoding='utf-8')
        staged.replace(path)
    return dict(result, version=VERSION, label_origin=ORIGIN, human_confirmed=False, position=example['position'],
                review_revision=example['review_revision'], decision_hash=decision_hash(example['decision']),
                recording_hash=recording_hash, source_hashes=[s['content_hash'] for s in example['sources']],
                names=[Path(s['path']).stem for s in example['sources']])


def events(measurements, tracks):
    """Observed handoffs on song bars. Unlocated songs contribute nothing."""
    from .dj_stems import ALIGNED
    rows = {side: [] for side in SIDES}
    maps = {}
    for m in measurements:
        for side, k in SIDES.items():
            mapping = m['alignment'][k]
            if mapping is None or mapping['score'] < ALIGNED:
                continue
            identity = m['source_hashes'][k]
            track = tracks[identity]
            seconds = (m['handoff'][('outgoing', 'incoming')[k]+'_seconds'] if m['handoff'] else
                       at(mapping, sum(m['marked_seconds'])/2))
            if identity not in maps:
                maps[identity] = cues.bars(track)
            times, x = maps[identity]
            index = cues.nearest(times, seconds, 240/(track.get('bpm') or 120)) if len(times) else None
            if index is not None:
                rows[side].append(dict(x=x, times=times, index=index, hashes=m['source_hashes'],
                                       position=m['position'], measured=m['handoff'] is not None))
    return rows


def execute(store, job, owner, work, progress):
    from ..improved_transitions import records_for_sources
    from .evidence import cached_evidence
    from .musical import analyze
    data, settings = job['payload']['snapshot'], store.settings
    def check():
        if not store.live(job['id'], owner):
            raise ValueError('Cancelled or superseded')
    if sha256(Path(data['recording'])) != data['recording_hash']:
        raise ValueError('The DJ recording changed. Import it again.')
    sources = {s['content_hash']: s for e in data['examples'] for s in e['sources']}
    tracks = {}
    for i, (identity, source) in enumerate(sources.items()):
        check()
        progress(f'Mapping song {i+1} of {len(sources)}', .02+.38*i/len(sources))
        record = records_for_sources([source], settings, live=lambda: store.live(job['id'], owner))[0]
        try:
            tracks[identity] = cached_evidence(source, record, None, settings)
        except ValueError:
            continue  # An unusable beat grid leaves this song out instead of guessing.
        tracks[identity]['music'] = analyze(tracks[identity])
    measured, skipped = [], []
    for i, example in enumerate(data['examples']):
        check()
        progress(f'Separating DJ transition {i+1} of {len(data["examples"])}', .4+.5*i/len(data['examples']))
        pair = [tracks.get(s['content_hash']) for s in example['sources']]
        if None in pair:
            skipped.append(example['position'])
            continue
        row = measurement(example, data['recording'], data['recording_hash'], pair, settings, work)
        if not current(row, example, data['recording_hash']):
            raise ValueError('Measurement does not belong to this review')
        measured.append(dict(row, marked_seconds=[example['decision']['mix_start'], example['decision']['mix_end']]))
    check()
    progress('Testing the DJ cue model on held-out songs', .92)
    model, reason = None, None
    try:
        model = cues.fit(events(measured, tracks))
        model.update(version=MODEL, density=cues.VERSION, measurement=VERSION, draft_id=data['draft_id'],
                     review_fingerprint=data['review_fingerprint'], recording_hash=data['recording_hash'],
                     examples=len(measured), positions=[m['position'] for m in measured])
        model['id'] = digest(model)
    except ValueError as exc:
        reason = str(exc)
    found = Counter(m['technique'] for m in measured if m['technique'])
    return dict(draft_id=data['draft_id'], review_fingerprint=data['review_fingerprint'], measurements=measured,
                skipped=skipped, model=model, model_reason=reason, techniques=dict(found),
                unclear=sum(m['technique'] is None for m in measured))


PREFIX = 'dj:'


def latest(workflow, draft_id=None):
    """Newest finished measurement per reference set, flagged when its reviews changed."""
    with workflow.db.connection() as c:
        rows = c.execute("""SELECT id,created_at,result_json FROM workflow_jobs WHERE status='succeeded' AND kind='playlist'
            AND json_extract(payload_json,'$.mode')='measure' ORDER BY rowid DESC""").fetchall()
    found = {}
    for row in rows:
        result = json.loads(row['result_json'])
        draft = result['draft_id']
        if draft in found or draft_id not in (None, draft):
            continue
        readiness = workflow.readiness(draft)
        found[draft] = dict(result, job=row['id'], created=row['created_at'], title=readiness['title'],
                            stale=readiness['review_fingerprint'] != result['review_fingerprint'])
    return found


def summary(workflow, draft_id):
    """Studio view without the bulky per-beat curves."""
    from .techniques import LIBRARY
    result = latest(workflow, draft_id).get(draft_id)
    if result is None:
        return dict(measured=False)
    labels = {**{k: v[0] for k, v in LIBRARY.items()}, 'cut': 'Quick cut'}
    model = result['model']
    return dict(measured=True, stale=result['stale'], created=result['created'], unclear=result['unclear'],
                skipped=result['skipped'], reason=result['model_reason'],
                techniques=[dict(label=labels[k], count=n) for k, n in sorted(result['techniques'].items(), key=lambda x: -x[1])],
                usable=usable(model) if model else [],
                evaluation={s: v['evaluation'] for s, v in model['sides'].items()} if model else None,
                transitions=[dict(position=m['position'], names=m['names'], label=labels.get(m['technique']), reason=m['reason'],
                                  bars=m['bars'], mix_seconds=(m['handoff'] or {}).get('mix_seconds'),
                                  moved=[bool(a and a['moved']) for a in m['alignment']],
                                  shift=m.get('cue_shift_seconds')) for m in result['measurements']])


def available(workflow):
    """Only current models that earned at least one side can be selected."""
    return [dict(id=PREFIX+r['job'], title=r['title'], examples=r['model']['examples'], created=r['created'], kind='dj')
            for r in latest(workflow).values() if r['model'] and not r['stale'] and usable(r['model'])]


def ranker(workflow, identity):
    result = next((r for r in latest(workflow).values() if PREFIX+r['job'] == identity), None)
    if result is None or result['stale'] or not result['model']:
        raise ValueError('Choose a current DJ cue model. Measure the reviews again if they changed.')
    if not usable(result['model']):
        raise ValueError('This DJ cue model has not beaten the simple baseline, so it cannot rank transitions.')
    model = {k: v for k, v in result['model'].items() if k != 'id'}
    model.update(source_model=identity, usable=usable(result['model']),
                 evaluation={s: v['evaluation'] for s, v in model['sides'].items()})
    model['id'] = digest(model)
    return model


def usable(model):
    """Only sides that beat the position baseline on held-out songs may influence V2."""
    return [side for side in SIDES if (model['sides'][side]['evaluation'] or {}).get('beats_baseline')]


def tips(model, tracks, check=lambda: None):
    """Per-song DJ preference curves for the sides that earned them."""
    if model['version'] != MODEL or model['id'] != digest({k: v for k, v in model.items() if k != 'id'}):
        raise ValueError('The DJ cue model changed. Measure the reviews again.')
    sides = usable(model)
    if not sides:
        raise ValueError('This DJ cue model has not beaten the simple baseline, so it cannot rank transitions.')
    curves = {side: [cues.preference(model, side, t) for t in tracks] for side in sides}
    result = []
    for i in range(len(tracks)-1):
        check()
        result.append(dict(model_id=model['id'], sides={side: [c.tolist() for c in curves[side][i+k]]
                                                        for side, k in SIDES.items() if side in sides}))
    return result


def rerank(pool, tip, a, b):
    """Bounded nudge toward bars where the reviewed DJ would hand over."""
    import numpy as np
    for c in pool:
        moments = c['phrase'].get('exchange_times')
        if not moments:
            continue
        distances = {}
        for side, (times, ranks) in tip['sides'].items():
            if times:
                distances[side] = float(ranks[int(np.argmin(abs(np.array(times)-moments[SIDES[side]])))])
        if not distances:
            continue
        distance = sum(distances.values())/len(distances)
        c['reference'] = dict(model_id=tip['model_id'], distances=distances, base_cost=c['cost'], weight=WEIGHT)
        c['scores']['reference'] = distance
        c['cost'] += WEIGHT*distance
        c.pop('id')
        c['id'] = digest(c)[:24]
