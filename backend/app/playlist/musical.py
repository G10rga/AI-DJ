"""Deterministic, revision-bound estimates of house arrangement and vocal phrases."""
from bisect import bisect_left

import numpy as np

from .planner import digest

VERSION = 'house-structure-1'


def vocal_phrases(rows, bar):
    phrases = []
    for row in rows:
        if not row.get('observed') or row['prominence'] < .2:
            continue
        # Bridge breath-sized pauses. A single quiet window is not a phrase ending.
        if phrases and row['start'] - phrases[-1]['end'] <= 2.25*bar:
            phrases[-1]['end'] = row['end']
        else:
            phrases.append(dict(start=row['start'], end=row['end']))
    starts = [r['start'] for r in rows]
    for phrase in phrases:
        cursor = phrase['end']
        for i in range(bisect_left(starts, cursor), len(rows)):
            r = rows[i]
            if r['start'] > cursor + .001 or not r.get('observed') or r['prominence'] >= .2:
                break
            cursor = r['end']
            if cursor >= phrase['end']+bar:
                break
        phrase['end_supported'] = bool(cursor >= phrase['end']+bar)
    return phrases


def cycles(strength):
    """Vote on phase independently at each scale. Abstain on ambiguous repeats."""
    found = []
    for period in (8, 16, 32):
        # Normalize partial final phrases so one extra bar cannot create a longer cycle.
        votes = [sum(strength[i::period])/max(1, len(strength[i::period])) for i in range(period)]
        best, second = sorted(range(period), key=lambda i: -votes[i])[:2]
        support = sum(x >= .4 for x in strength[best::period])
        if support < 2 or votes[best] <= 1.2*votes[second]:
            continue
        if any(best % item['bars'] != item['offset'] for item in found):
            continue
        found.append(dict(bars=period, offset=best, repeats=support))
    return found


def analyze(e):
    beats = np.asarray(e['beats'])
    bar = 240 / (e.get('bpm') or 120)
    phrases = vocal_phrases(e['vocals'], bar)
    result = dict(version=VERSION, evidence_id=e['id'], vocals=phrases, bars=[], cycles=[])
    if len(beats) < 9 or not e['downbeats'] or not e['features']:
        return result
    # A spurious beat must not rotate every subsequent phrase.
    grid, observed = [], set()
    for time in e['downbeats']:
        if grid:
            gap = time-grid[-1]
            if gap < .55*bar:
                continue
            count = round(gap/bar)
            grid.extend(np.linspace(grid[-1], time, count+1)[1:-1].tolist())
        observed.add(len(grid))
        grid.append(time)
    grid = np.asarray(grid)
    rows = e['features']
    starts = [r['start'] for r in rows]
    n = len(grid)-1
    levels = np.full((n, 2), np.nan)
    for i, (left, right) in enumerate(zip(grid, grid[1:])):
        sample = rows[bisect_left(starts, left-.001):bisect_left(starts, right-.001)]
        if len(sample) >= 3 and all('rms' in r and 'bass_rms' in r for r in sample):
            levels[i] = [np.mean([r[key] for r in sample]) for key in ('rms', 'bass_rms')]
    valid = np.isfinite(levels).all(axis=1)
    if not valid.any():
        return result
    scale = np.maximum(np.percentile(levels[valid], 80, axis=0), 1e-6)
    levels = np.clip(levels/scale, 0, 2)
    marks = set()
    for section in e['sections']:
        if 'time' in section:
            i = int(np.argmin(abs(grid-section['time'])))
            if abs(grid[i]-section['time']) < .3*bar:
                marks.add(i)
    strength, roles = [], []
    for i in range(n):
        lo, hi = max(0, i-4), min(n, i+4)
        here = levels[i]
        before = levels[lo:i].mean(0) if i else here
        after = levels[i:hi].mean(0)
        known = valid[lo:hi].all() and i in observed and i+1 in observed
        change = float(np.max(abs(after-before))) if known else 0.
        strength.append(min(1., change + (.55 if i in marks else 0.)) if known else 0.)
        energy, bass = here
        if not known or energy < .04:
            role = 'unknown'
        elif before[1] < .56 and after[1] >= .78 and bass >= .72 and i >= 2:
            role = 'drop'
        elif i < min(16, n*.2) and (bass < .65 or energy < .72):
            role = 'intro'
        elif i >= max(n-16, n*.8) and (bass < .65 or energy < .72):
            role = 'outro'
        elif hi-i >= 3 and levels[hi-1, 0]-energy > .23 and bass < .72:
            role = 'build'
        elif bass < .5 and (before[1] >= .5 or energy < .8):
            role = 'breakdown'
        else:
            role = 'groove'
        roles.append(role)
    result['cycles'] = cycles(strength)
    for i, role in enumerate(roles):
        periods = [c['bars'] for c in result['cycles'] if i % c['bars'] == c['offset']]
        result['bars'].append(dict(time=float(grid[i]), role=role, strength=round(strength[i], 3),
                                   periods=periods if role != 'unknown' else [],
                                   energy=round(float(levels[i, 0]), 3) if valid[i] else None))
    result['id'] = digest(result)
    return result


class Context:
    def __init__(self, track):
        self.map = track.get('music') or analyze(track)
        self.rows = self.map['bars']
        self.times = [r['time'] for r in self.rows]
        self.phrases = self.map['vocals']
        self.starts = [r['start'] for r in self.phrases]
        self.radius = 60/(track.get('bpm') or 120)

    def at(self, time):
        i = bisect_left(self.times, time)
        for j in (i, i-1):
            if 0 <= j < len(self.rows) and abs(self.times[j]-time) < self.radius:
                return self.rows[j]
        return dict(role='unknown', periods=[], strength=0., energy=None)

    def ongoing(self, time):
        i = bisect_left(self.starts, time)-1
        return i >= 0 and self.phrases[i]['end'] > time


def rank(outgoing, incoming):
    # A steady groove can support a low-energy intro. Avoid handing off into a hole.
    a, b = outgoing, incoming
    shared = set(a['periods']) & set(b['periods'])
    phrase = 1 - max(shared or [0])**.5 / 32**.5
    if not shared:
        phrase -= .15*sum(bool(r['periods']) for r in (a, b))
    change = 1 - (a['strength']+b['strength'])/2
    energy = .5 if None in (a['energy'], b['energy']) else min(1., abs(a['energy']-b['energy']))
    role = {'drop': 0., 'groove': .2, 'intro': .45, 'breakdown': .85, 'outro': 1.}.get(b['role'], .5)
    if a['role'] == 'drop':
        role = 1.
    return .4*phrase + .2*change + .2*energy + .2*role
