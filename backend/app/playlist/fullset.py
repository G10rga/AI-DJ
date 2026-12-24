"""Set-level routing: relative energy, harmony, tempo and playable entrances.

The opener and every manually edited handoff stay together as fixed blocks, so
repeated songs and saved transitions keep their meaning after a reorder. Route
scores are heuristics, not a trained owner-preference model; the best routes are
checked against the real continuous planner before one is offered.
"""
from copy import deepcopy
import math
import re

import numpy as np

from .planner import candidates, joint_plan

VERSION = 'full-set-1'
GOALS = {
    'arc': 'Warm up, peak, then ease off',
    'build': 'Keep building',
    'steady': 'Hold the groove',
    'release': 'Wind down',
}
# Relative weights of the per-track energy components (normalized across the set).
COMPONENTS = dict(loudness=.30, bass=.20, activity=.20, sustain=.15, tempo=.15)
# The selected energy goal leads; tempo, key and entrance costs separate routes with a similar shape.
ROUTE_WEIGHTS = dict(entrance=1.0, tempo=.30, harmony=.20, shape=1.0, jump=.15)
SHORTLIST = 4      # Routes whose real entrances are scored per search round.
VERIFY = 5         # Continuous planner checks. A failed pair is excluded before the next one.
ROUNDS = 24        # Search rounds; each excludes a pair or checks a route.
PAIR_BUDGET = 120  # Pair placement searches per proposal.
STATE_CAP = 4000   # Search stays exact below this many partial routes per depth.
NAMES = ['C', 'C♯', 'D', 'E♭', 'E', 'F', 'F♯', 'G', 'A♭', 'A', 'B♭', 'B']


def target(goal, x):
    if goal == 'arc':
        return .15+.85*x/.7 if x <= .7 else 1-.4*(x-.7)/.3
    if goal == 'build':
        return .1+.9*x
    if goal == 'release':
        return 1-.85*x
    return None


def components(e):
    """Uncalibrated per-track measurements; None when the song lacks beat features."""
    rows = [r for r in e.get('features') or [] if r.get('rms') is not None]
    if len(rows) < 16 or not e.get('bpm'):
        return None
    rms = np.array([r['rms'] for r in rows], dtype=float)
    loud = 20*np.log10(np.maximum(rms, 1e-9))
    body = rms >= np.percentile(rms, 50)
    bass = np.array([r.get('bass_rms', np.nan) for r in rows], dtype=float)
    ratio = bass[body]/np.maximum(rms[body], 1e-9)
    change = np.array([r.get('spectral_change', np.nan) for r in rows], dtype=float)
    return dict(loudness=float(np.percentile(loud, 75)),
                bass=float(np.nanmedian(ratio)) if np.isfinite(ratio).any() else None,
                activity=float(np.nanmedian(change)) if np.isfinite(change).any() else None,
                sustain=float(np.mean(loud >= np.percentile(loud, 90)-3)),
                tempo=float(e['bpm']))


def track_energy(evidences):
    """Relative 0–1 energy within this set, from beat measurements and tempo."""
    measured = [components(e) for e in evidences]
    known = [i for i, m in enumerate(measured) if m is not None]
    totals = np.zeros(len(evidences))
    for key, weight in COMPONENTS.items():
        values = np.array([measured[i][key] if measured[i][key] is not None else np.nan for i in known])
        if not len(values) or not np.isfinite(values).any():
            continue
        values = np.where(np.isfinite(values), values, np.nanmedian(values))
        spread = np.std(values)
        if spread > 1e-9:
            totals[known] += weight*(values-values.mean())/spread
    result = []
    lo, hi = (totals[known].min(), totals[known].max()) if known else (0, 0)
    for i, m in enumerate(measured):
        if m is None or hi-lo < 1e-9:
            level = .5
        else:
            level = float((totals[i]-lo)/(hi-lo))
        result.append(dict(energy=round(level, 3), known=m is not None,
                           components=None if m is None else {k: (round(v, 4) if v is not None else None)
                                                             for k, v in m.items()}))
    return result


def camelot(key):
    if not key or key == 'Unknown':
        return None
    parts = key.split()
    if len(parts) < 2 or parts[0] not in NAMES or parts[1] not in ('major', 'minor'):
        return None
    pitch = NAMES.index(parts[0])
    if parts[1] == 'minor':
        pitch = (pitch+3) % 12  # Relative major shares the wheel number.
    return (7*pitch+7) % 12+1, 'A' if parts[1] == 'minor' else 'B'


def harmonic_distance(a, b):
    x, y = camelot(a), camelot(b)
    if x is None or y is None:
        return .4
    step = abs(x[0]-y[0]); step = min(step, 12-step)
    if step == 0:
        return 0. if x[1] == y[1] else .25
    if step == 1 and x[1] == y[1]:
        return .25
    return min(1., .45+.12*step+(.1 if x[1] != y[1] else 0.))


def tempo_distance(a, b):
    if not a.get('bpm') or not b.get('bpm'):
        return 1.
    return min(1., abs(math.log(a['bpm']/b['bpm']))/.1)


def blocks(count, manual):
    """Position groups that must stay adjacent. The first block holds the opener."""
    groups = [[0]]
    for i in range(1, count):
        if i-1 in manual:
            groups[-1].append(i)
        else:
            groups.append([i])
    return groups


def remap(order, transitions):
    """Keep each saved transition whose pair is still adjacent, in the same direction."""
    position = {source: p for p, source in enumerate(order)}
    kept = {}
    for key, edit in transitions.items():
        i = int(key)
        p = position.get(i)
        if p is not None and p+1 < len(order) and order[p+1] == i+1:
            kept[str(p)] = deepcopy(edit)
    return kept


class Router:
    def __init__(self, evidences, transitions, goal, engine='classic'):
        if goal not in GOALS:
            raise ValueError('Choose a supported energy goal')
        self.propose = candidates
        if engine in ('v2', 'v2-stems'):
            from .v2 import propose, propose_stems
            self.propose = propose_stems if engine == 'v2-stems' else propose
        elif engine != 'classic':
            raise ValueError('Unknown playlist engine')
        self.evidences, self.goal = evidences, goal
        self.manual = {int(k) for k in transitions}
        self.transitions = transitions
        self.energy = track_energy(evidences)
        self.groups = blocks(len(evidences), self.manual)
        self.entrances = {}
        self.banned = set()  # Ordered pairs the continuous planner could not join.

    def pair(self, x, y):
        a, b = self.evidences[x], self.evidences[y]
        jump = abs(self.energy[x]['energy']-self.energy[y]['energy'])
        same = a['id'] == b['id'] or (a.get('reference', {}).get('source_hash') is not None and
                                      a.get('reference', {}).get('source_hash') == b.get('reference', {}).get('source_hash'))
        return dict(tempo=tempo_distance(a, b), harmony=harmonic_distance(a.get('key'), b.get('key')),
                    jump=jump, repeat=1. if same else 0.)

    def shape(self, position, source):
        n = len(self.evidences)
        goal = target(self.goal, position/max(1, n-1))
        return 0. if goal is None else abs(self.energy[source]['energy']-goal)

    def parts(self, order, entrances=None):
        n = len(order)
        joins = [self.pair(x, y) for x, y in zip(order, order[1:])]
        result = dict(tempo=float(np.mean([j['tempo'] for j in joins])) if joins else 0.,
                      harmony=float(np.mean([j['harmony'] for j in joins])) if joins else 0.,
                      jump=float(np.mean([j['jump'] for j in joins])) if joins else 0.,
                      repeat=float(sum(j['repeat'] for j in joins)),
                      shape=float(np.mean([self.shape(p, s) for p, s in enumerate(order)])) if n else 0.)
        if entrances is not None:
            result['entrance'] = float(np.mean(entrances)) if entrances else 0.
        return result

    def score(self, parts):
        w = dict(ROUTE_WEIGHTS)
        if self.goal == 'steady':
            w['jump'], w['shape'] = .5, 0.
        return sum(w[k]*parts[k] for k in w if k in parts)+parts['repeat']

    def search(self, keep):
        """K-best routes over block subsets; exact unless the state cap is reached."""
        first, rest = self.groups[0], self.groups[1:]
        n = len(self.evidences)
        w = dict(ROUTE_WEIGHTS)
        if self.goal == 'steady':
            w['jump'], w['shape'] = .5, 0.
        joins = max(1, n-1)

        def step(x, y):
            p = self.pair(x, y)
            return (w['tempo']*p['tempo']+w['harmony']*p['harmony']+w['jump']*p['jump'])/joins+p['repeat']

        def block_cost(group, start):
            cost = sum(w['shape']*self.shape(start+j, s)/n for j, s in enumerate(group))
            return cost+sum(step(x, y) for x, y in zip(group, group[1:]))

        states = {(0, -1): [(block_cost(first, 0), tuple(first))]}
        for _ in rest:
            following = {}
            for (mask, last), routes in states.items():
                for b, group in enumerate(rest):
                    if mask >> b & 1:
                        continue
                    if (routes[0][1][-1], group[0]) in self.banned:
                        continue
                    for cost, order in routes:
                        value = cost+step(order[-1], group[0])+block_cost(group, len(order))
                        bucket = following.setdefault((mask | 1 << b, b), [])
                        bucket.append((value, order+tuple(group)))
            for key in following:
                following[key] = sorted(following[key])[:keep]
            if sum(len(v) for v in following.values()) > STATE_CAP:
                ranked = sorted(following.items(), key=lambda item: item[1][0][0])
                following = dict(ranked[:max(1, STATE_CAP//keep)])
            states = following
        finished = sorted(route for routes in states.values() for route in routes)
        unique, seen = [], set()
        for cost, order in finished:
            if order not in seen:
                seen.add(order); unique.append((cost, list(order)))
        return unique[:keep]

    def entrance(self, x, y, check=None):
        """Best placement cost from the project's own pair search, or None when it has none."""
        a, b = self.evidences[x], self.evidences[y]
        key = (a['id'], b['id'])
        if key not in self.entrances:
            if check:
                check()
            options = []
            if a.get('beats') and b.get('beats'):
                options = self.propose(a, b) or self.propose(a, b, expand=True)
            self.entrances[key] = min(float(c['cost']) for c in options) if options else None
        return self.entrances[key]

    def route_entrances(self, order, check=None):
        """Entrance costs, stopping at the first pair without a placement (which is excluded)."""
        values = []
        for x, y in zip(order, order[1:]):
            if x in self.manual and y == x+1:
                continue  # A saved handoff is planned from its own settings.
            value = self.entrance(x, y, check)
            if value is None:
                self.banned.add((x, y))
                return None, (x, y)
            values.append(value)
        return values, None


def propose_order(evidences, transitions, goal='arc', *, engine='classic', progress=None, check=None):
    progress = progress or (lambda *_: None)
    router = Router(evidences, transitions, goal, engine)
    current = list(range(len(evidences)))
    base = dict(version=VERSION, goal=goal, goal_label=GOALS[goal], energy=router.energy,
                kept=sorted(router.manual), engine=engine)
    if len(evidences) < 3 or len(router.groups) < 3:
        # Two songs, or everything is locked by the opener and saved handoffs.
        return dict(base, order=current, verified=None, routes=[], changed=False,
                    reason='Nothing to reorder: the opener and saved transitions fix this order.',
                    predicted=predicted(router, current), fit=dict(current=router.parts(current)['shape'],
                                                                   suggested=router.parts(current)['shape']),
                    transitions_map={})
    ranked, chosen, scored, checks = [], None, {tuple(current)}, 0
    # The current order competes on the same terms, so a suggestion must beat it.
    values, missing = router.route_entrances(current, check)
    if values is None:
        ranked.append(dict(order=current, current=True, verified=False, failed_pair=list(missing), cost=None,
                           reason='No placement for one pair in this order.'))
    else:
        parts = router.parts(current, values)
        ranked.append(dict(order=current, current=True, parts=parts, cost=router.score(parts)))
    for round_number in range(ROUNDS):
        progress(f'Ranking set routes by energy, key, tempo and playable entrances ({round_number+1})',
                 .38+.5*round_number/ROUNDS)
        for _, order in router.search(SHORTLIST):
            if tuple(order) in scored or len(router.entrances) >= PAIR_BUDGET:
                continue
            scored.add(tuple(order))
            values, missing = router.route_entrances(order, check)
            if values is None:
                ranked.append(dict(order=order, verified=False, failed_pair=list(missing), cost=None,
                                   reason='No placement for one pair in this order.'))
                continue
            parts = router.parts(order, values)
            ranked.append(dict(order=order, parts=parts, cost=router.score(parts)))
        ranked.sort(key=lambda route: (route['cost'] is None, route['cost'] or 0, route['order']))
        route = next((r for r in ranked if 'verified' not in r and
                      not any(pair in router.banned for pair in zip(r['order'], r['order'][1:]))), None)
        if route is None:
            if not router.search(1) or len(router.entrances) >= PAIR_BUDGET:
                break
            continue  # Excluded pairs changed the search; rank the next routes.
        if check:
            check()
        checks += 1
        progress(f'Checking route {checks} with the continuous planner', .42+.5*round_number/ROUNDS)
        try:
            plan = joint_plan([evidences[i] for i in route['order']], remap(route['order'], transitions),
                              engine=engine)
            route.update(verified=True, plan_cost=float(np.mean([j['cost'] for j in plan['joins']])),
                         techniques=[j.get('technique', {}).get('label') for j in plan['joins']])
            chosen = route
            break
        except ValueError as exc:
            route.update(verified=False, reason=str(exc))
            found = re.search(r'Transition (\d+)', str(exc))
            if not found or checks >= VERIFY:
                break
            k = int(found.group(1))-1
            pair = tuple(route['order'][k:k+2])
            if len(pair) < 2 or (pair[0] in router.manual and pair[1] == pair[0]+1):
                break  # A saved transition fails in every order; reordering cannot repair it.
            route['failed_pair'] = list(pair)
            router.banned.add(pair)
    for route in ranked:
        route.setdefault('verified', None)
    if chosen is None:
        return dict(base, order=None, verified=False, routes=ranked, changed=False,
                    excluded_pairs=sorted(map(list, router.banned)), isolated=isolated(router, check),
                    reason='None of the top routes produced a continuous plan. Keep the current order or correct beat grids.',
                    predicted=[], fit=dict(current=router.parts(current)['shape'], suggested=None),
                    transitions_map={})
    order = chosen['order']
    mapping = {}
    for key in transitions:
        moved = remap(order, {key: transitions[key]})
        if moved:
            mapping[key] = next(iter(moved))
    return dict(base, order=order, verified=True, routes=ranked, changed=order != current,
                excluded_pairs=sorted(map(list, router.banned)),
                reason=None if order != current else 'The current order already fits this goal best.',
                predicted=predicted(router, order),
                fit=dict(current=router.parts(current)['shape'], suggested=chosen['parts']['shape']),
                transitions_map=mapping)


def isolated(router, check=None):
    """Songs that no order can place: no entrance from any song, or no exit to any."""
    n = len(router.evidences)
    def joinable(x, y):
        return (x in router.manual and y == x+1) or router.entrance(x, y, check) is not None
    entrance = [s for s in range(1, n) if not any(joinable(o, s) for o in range(n) if o != s)]
    exit = [s for s in range(n) if not any(joinable(s, o) for o in range(1, n) if o != s)]
    # Only the final song may lack an exit.
    return dict(no_entrance=entrance, no_exit=exit if len(exit) > 1 or 0 in exit else [])


def predicted(router, order):
    n = len(order)
    rows = []
    for p, source in enumerate(order):
        goal = target(router.goal, p/max(1, n-1))
        e = router.evidences[source]
        rows.append(dict(index=source, energy=router.energy[source]['energy'],
                         target=None if goal is None else round(goal, 3),
                         bpm=e.get('bpm'), key=e.get('key'), known=router.energy[source]['known']))
    return rows
