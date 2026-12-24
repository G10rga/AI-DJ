"""Positive-only DJ handoff model on each song's own bars.

p(bar | song) is proportional to exp(weights . features(bar)). The other bars only
normalize the density; none of them is recorded or trained as a rejected cue.
"""
import math

import numpy as np

VERSION = 'dj-cue-density-1'
SIDES = ('exit', 'entry')
POSITION = ('position', 'position_squared')
FEATURES = (*POSITION, 'boundary', 'phrase', 'vocal_before', 'vocal_after', 'vocal_ends',
            'energy', 'energy_change', 'bass_change', 'drop', 'breakdown')
# Fixed before evaluation. Small data picks a small set inside every fold.
SETS = {'position': POSITION, 'structure': (*POSITION, 'boundary', 'phrase'),
        'vocals': (*POSITION, 'boundary', 'phrase', 'vocal_before', 'vocal_after', 'vocal_ends'), 'full': FEATURES}
RIDGES = (3., 10., 30.)
MINIMUM = 12  # Fewer events cannot support even the evaluation.


def bars(track):
    """One finite feature row per mapped bar. Unknown evidence stays neutral."""
    rows = track['music']['bars']
    duration = track['duration']
    beats = track['features']
    starts = np.array([b['start'] for b in beats])
    vocal = track['vocals']
    left = np.array([v['start'] for v in vocal])
    right = np.array([v['end'] for v in vocal])
    prominence = np.array([v['prominence'] if v.get('observed') else np.nan for v in vocal])
    scale = {k: max(1e-6, float(np.percentile([b[k] for b in beats], 80))) for k in ('rms', 'bass_rms')}
    levels = {k: np.array([b[k] for b in beats])/scale[k] for k in scale}
    bar = 240/(track.get('bpm') or 120)

    def level(key, a, b):
        values = levels[key][(starts >= a-.01) & (starts < b-.01)]
        return float(np.clip(values.mean(), 0, 2)) if len(values) else None

    def sung(a, b):
        values = prominence[(right > a) & (left < b)] if len(vocal) else np.empty(0)
        values = values[np.isfinite(values)]
        return float(np.mean(values >= .2)) if len(values) else .5

    times, features = [], []
    for row in rows:
        t = row['time']
        x = t/duration
        before, after = sung(t-2*bar, t), sung(t, t+2*bar)
        energy = [level('rms', t-4*bar, t), level('rms', t, t+4*bar)]
        bass = [level('bass_rms', t-4*bar, t), level('bass_rms', t, t+4*bar)]
        change = [0. if None in pair else pair[1]-pair[0] for pair in (energy, bass)]
        times.append(t)
        features.append([x, x*x, row['strength'], math.log2(max(row['periods'] or [4])/4)/3,
                         before, after, max(0., before-after),
                         .5 if energy[1] is None else energy[1], *change,
                         float(row['role'] == 'drop'), float(row['role'] in ('breakdown', 'build'))])
    return np.array(times), np.array(features, dtype=float).reshape(-1, len(FEATURES))


def nearest(times, seconds, bar):
    i = int(np.argmin(abs(times-seconds)))
    return i if abs(times[i]-seconds) <= bar else None


def density(model, x):
    z = (x[:, model['columns']]-model['center'])/model['scale'] @ np.asarray(model['weights'])
    z -= z.max()
    p = np.exp(z)
    return p/p.sum()


def fit_side(events, columns, ridge):
    """Penalized maximum likelihood, solved with damped Newton steps."""
    xs = [e['x'][:, columns] for e in events]
    # Every song counts equally when standardizing, however long it is.
    center = np.mean([x.mean(0) for x in xs], axis=0)
    scale = np.sqrt(np.maximum(np.mean([((x-center)**2).mean(0) for x in xs], axis=0), 1e-6))
    zs = [(x-center)/scale for x in xs]
    w = np.zeros(len(columns))

    def loss(w):
        total = .5*ridge*w @ w
        for z, e in zip(zs, events):
            s = z @ w
            top = s.max()
            total += top+math.log(np.exp(s-top).sum())-s[e['index']]
        return total

    value = loss(w)
    for _ in range(60):
        gradient, hessian = ridge*w, ridge*np.eye(len(w))
        for z, e in zip(zs, events):
            s = z @ w
            p = np.exp(s-s.max())
            p /= p.sum()
            mean = p @ z
            gradient = gradient+mean-z[e['index']]
            hessian = hessian+(z*p[:, None]).T @ z-np.outer(mean, mean)
        step = np.linalg.solve(hessian, gradient)
        size = 1.
        while size > 1e-4 and loss(w-size*step) > value:
            size /= 2
        w = w-size*step
        updated = loss(w)
        if abs(value-updated) < 1e-9:
            break
        value = updated
    return dict(columns=list(map(int, columns)), center=center.tolist(), scale=scale.tolist(),
                weights=w.tolist(), ridge=float(ridge))


def disjoint(events, index):
    """Training rows that share neither song with the held-out transition."""
    held = set(events[index]['hashes'])
    return [e for i, e in enumerate(events) if i != index and not held & set(e['hashes'])]


def choose(events, names=tuple(SETS)):
    """Feature set and ridge with the best song-disjoint likelihood in these events."""
    folds = [(e, train) for i, e in enumerate(events) if len(train := disjoint(events, i)) >= 4]
    def score(option):
        name, ridge = option
        columns = [FEATURES.index(f) for f in SETS[name]]
        return sum(math.log(density(fit_side(train, columns, ridge), e['x'])[e['index']]) for e, train in folds)
    name, ridge = max(((n, r) for n in names for r in RIDGES), key=score)
    return name, [FEATURES.index(f) for f in SETS[name]], ridge


def summary(p, event):
    """Bits, percentile and distance for the bar the DJ really used."""
    k = event['index']
    order = float((p > p[k]).sum()+.5*((p == p[k]).sum()-1))/max(1, len(p)-1)
    middle = event['times'][int(np.searchsorted(np.cumsum(p), .5))]
    return math.log2(p[k]*len(p)), 1-order, abs(middle-event['times'][k])


def interval(values, seed=7):
    values = np.asarray(values)
    samples = np.random.default_rng(seed).choice(values, (4000, len(values))).mean(1)
    return [float(v) for v in np.percentile(samples, [5, 95])]


def evaluate(events):
    """Leave one transition out. Songs stay disjoint and every choice is made inside the fold."""
    rows = []
    for i, event in enumerate(events):
        train = disjoint(events, i)
        if len(train) < 8:
            continue
        rows.append([summary(density(fit_side(train, *choose(train, names)[1:]), event['x']), event)
                     for names in (tuple(SETS), ('position',))])
    if len(rows) < 8:
        return None
    r = np.array(rows)
    gain = r[:, 0, 0]-r[:, 1, 0]
    low, high = interval(gain)
    def side(k):
        return dict(bits=float(r[:, k, 0].mean()), percentile=float(np.median(r[:, k, 1])),
                    median_error_seconds=float(np.median(r[:, k, 2])))
    return dict(examples=len(rows), model=side(0), baseline=side(1), gain_bits=float(gain.mean()),
                gain_interval=[low, high], beats_baseline=low > 0)


def fit(events):
    """events: {'exit': [...], 'entry': [...]} with x, times, index and hashes."""
    model = dict(version=VERSION, features=list(FEATURES), sides={}, active=False)
    for side in SIDES:
        rows = events[side]
        if len(rows) < MINIMUM:
            raise ValueError(f'Measure at least {MINIMUM} DJ handoffs before fitting cue preferences')
        name, columns, ridge = choose(rows)
        model['sides'][side] = dict(fit_side(rows, columns, ridge), feature_set=name, examples=len(rows),
                                    evaluation=evaluate(rows))
    return model


def preference(model, side, track):
    """0 for the bar this model finds most DJ-like in the song, 1 for the least."""
    times, x = bars(track)
    if not len(times):
        return np.empty(0), np.empty(0)
    p = density(model['sides'][side], x)
    if not np.isfinite(p).all():
        raise ValueError('Invalid DJ cue density')
    ranks = np.array([(p > v).sum()+.5*((p == v).sum()-1) for v in p])/max(1, len(p)-1)
    return times, ranks
