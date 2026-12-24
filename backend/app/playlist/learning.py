"""Opt-in V2 placement recommendations from included, revision-pinned DJ reviews."""
import json
import math

import numpy as np

from scripts.setup_timeline import sha256
from ..planning.decision_learning import VERSION as DATA_VERSION, source_features, source_split
from .planner import digest

VERSION = 'v2-reference-ridge-1'
WEIGHT = .12


def predict(model, vector):
    if model['version'] != VERSION:
        raise ValueError('Unsupported V2 reference model')
    z = (np.asarray(vector)-model['center'])/model['scale']
    output = np.asarray(model['mean']) + np.clip(z, -3, 3) @ model['coefficients']
    if output.shape != (5,) or not np.isfinite(output).all():
        raise ValueError('Invalid V2 cue prediction')
    return np.clip(output, 0, 1)


def fit(rows):
    if len(rows) < 2:
        raise ValueError('Include at least two DJ transitions')
    split = source_split(rows)
    x = np.asarray([r['x'] for r in rows], dtype=float)
    y = np.asarray([r['y'] for r in rows], dtype=float)
    if (x.shape != (len(rows), 130) or y.shape != (len(rows), 5)
            or not np.isfinite(x).all() or not np.isfinite(y).all()):
        raise ValueError('Invalid reference training features')
    train = split['train']
    center, scale = x[train].mean(0), np.maximum(x[train].std(0), 1e-5)
    z = np.clip((x[train]-center)/scale, -3, 3)
    mean = y[train].mean(0)
    # Solve in sample space. Strong shrinkage for a small, single-mix corpus.
    penalty = 2*x.shape[1]
    coefficients = z.T @ np.linalg.solve(z @ z.T + penalty*np.eye(len(train)), y[train]-mean)
    model = dict(version=VERSION, split=split, center=center.tolist(), scale=scale.tolist(),
                 mean=mean.tolist(), coefficients=coefficients.tolist(), penalty=penalty,
                 evaluation=None, examples=len(rows), active=False)
    held = split['evaluation']
    if held:
        estimates = np.array([predict(model, x[i]) for i in held])
        seconds = np.repeat([rows[i]['durations'] for i in held], 2, axis=1)
        def metrics(pred):
            error = pred-y[held]
            return dict(normalized_mse=float(np.mean(error**2)),
                        cue_mae_seconds=float(np.mean(abs(error[:, :4]*seconds))),
                        overlap_mae_seconds=float(np.mean(abs(129**pred[..., 4]-129**y[held, 4]))))
        model['evaluation'] = dict(examples=len(held), ridge=metrics(estimates), baseline=metrics(mean))
    return model


def available(workflow):
    versions, seen = [], {}
    for item in workflow.models():
        draft = item['draft_id']
        if draft not in seen:
            seen[draft] = workflow.readiness(draft)
        current = seen[draft]
        if item['review_fingerprint'] == current['review_fingerprint']:
            versions.append(dict(id=item['id'], title=current['title'], examples=current['examples'],
                                 created=item['created_at'], kind='ridge'))
    from .dj_training import available as measured
    return [*measured(workflow), *versions]


def train(workflow, identity):
    from .dj_training import PREFIX, ranker
    if isinstance(identity, str) and identity.startswith(PREFIX):
        return ranker(workflow, identity)
    if not isinstance(identity, str) or not any(v['id'] == identity for v in available(workflow)):
        raise ValueError('Choose a current training snapshot from Learning')
    folder, record = workflow.model(identity)
    manifest = json.loads((folder/'manifest.json').read_text(encoding='utf8'))
    path = folder/'dataset.json'
    if sha256(path) != manifest['files']['dataset.json']:
        raise ValueError('Reference dataset changed')
    dataset = json.loads(path.read_text(encoding='utf8'))
    snapshot = dataset['snapshot']
    if dataset['version'] != DATA_VERSION or snapshot['review_fingerprint'] != record['review_fingerprint']:
        raise ValueError('Reference model provenance changed')
    for row, example in zip(dataset['rows'], snapshot['examples'], strict=True):
        decision = example['decision']
        if (decision['reviewed'] is not True or decision['learn'] is not True
                or example['review_revision'] != row['review_revision'] or row['position'] != example['position']
                or row['source_hashes'] != [s['content_hash'] for s in example['sources']]):
            raise ValueError('Unapproved or inconsistent training example')
    model = fit(dataset['rows'])
    model.update(source_model=identity, manifest_hash=record['manifest_hash'],
                 dataset_hash=manifest['files']['dataset.json'], draft_id=snapshot['draft_id'],
                 review_fingerprint=record['review_fingerprint'])
    model['id'] = digest(model)
    return model


def recommendations(workflow, model, sources, tracks, check):
    if model['id'] != digest({k:v for k,v in model.items() if k != 'id'}):
        raise ValueError('V2 checkpoint changed')
    if workflow.readiness(model['draft_id'])['review_fingerprint'] != model['review_fingerprint']:
        raise ValueError('Reference reviews changed. Train a current V2 project from Learning.')
    from .dj_training import MODEL, tips as measured_tips
    if model['version'] == MODEL:
        return measured_tips(model, tracks, check)
    vectors = []
    for source, track in zip(sources, tracks, strict=True):
        check()
        seconds = track['duration']
        frames = workflow.reviews.references._features({**source, 'duration_seconds': seconds})
        vectors.append(source_features(frames, seconds))
    tips = []
    for i in range(len(vectors)-1):
        y = predict(model, vectors[i]+vectors[i+1])
        tips.append(dict(model_id=model['id'], normalized=y.tolist(),
                         overlap_seconds=float(129**y[4]-1),
                         outgoing_seconds=float(y[0]*tracks[i]['duration']),
                         incoming_seconds=float(y[2]*tracks[i+1]['duration'])))
    return tips


def rerank(pool, tip, a, b):
    if 'sides' in tip:
        from .dj_training import rerank as measured_rerank
        return measured_rerank(pool, tip, a, b)
    for c in pool:
        actual = [c['a_cue']/a['duration'], c['a_end']/a['duration'],
                  c['b_cue']/b['duration'], c['b_end']/b['duration'],
                  math.log1p(c['duration'])/math.log(129)]
        error = abs(np.array(actual)-tip['normalized'])
        distance = float(np.clip(.6*error[:4].mean()+.4*error[4], 0, 1))
        c['reference'] = dict(**tip, base_cost=c['cost'], weight=WEIGHT)
        c['scores']['reference'] = distance
        c['cost'] += WEIGHT*distance
        c.pop('id')
        c['id'] = digest(c)[:24]
