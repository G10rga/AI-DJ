"""Experimental bar-aligned exchanges with measured stereo level checks."""
from bisect import bisect_right

import numpy as np
import soundfile as sf

from .musical import Context, rank
from .techniques import eligible, validate_choice
from .planner import WEIGHTS as BASE, candidates, costs, digest, validate_automation

WEIGHTS = {**BASE, 'boundary': .14, 'short': .08, 'musical': .25}


def clear(rows, starts, left, right):
    """Require continuous observations, including the space between vocal syllables."""
    cursor = left
    for i in range(max(0, bisect_right(starts, left)-1), len(rows)):
        row = rows[i]
        if row['end'] <= cursor:
            continue
        if row['start'] > cursor + 1e-5 or not row.get('observed') or row['prominence'] >= .2:
            return False
        cursor = row['end']
        if cursor >= right:
            return True
    return False


def propose_stems(a, b, edit=None, *, expand=False):
    # Editor automation sits after the stem mix, just as in the live worklet.
    edit = dict(edit or {})
    if 'preset' in edit or 'automation' not in edit:
        return propose(a, b, edit, expand=expand, stems=True)
    automation = validate_automation(edit.pop('automation'))
    choices = propose(a, b, edit, expand=expand, stems=True)
    for choice in choices:
        choice['phrase']['custom_deck'] = True
        choice['automation'] = automation
        choice['scores'].update(costs(a, b, choice))
        choice['cost'] = sum(choice['scores'][k]*v for k, v in WEIGHTS.items())
        choice.pop('id')
        choice['id'] = digest(choice)[:24]
    return sorted(choices, key=lambda c: (c['cost'], c['id']))


def exchange(c, bar, hold):
    """Gradual gain with a one-beat bass exchange on the selected bar."""
    beats = np.asarray(c['output_beats'])/c['duration']
    i = bar*4
    left, mid, right = map(float, beats[[i-4, i, i+4]])
    lo, hi = map(float, beats[[i-1, i+1]])
    controls = c['automation']
    for side, incoming in [('a', False), ('b', True)]:
        def points(values):
            return [[float(x), y] for x, y in sorted(dict(values).items())]
        controls[side]['gain'] = points([
            (left, .18 if incoming else (1 if hold else .98)), (mid, .72), (right, .98 if incoming else .18),
            (0, int(not incoming)), (1, int(incoming))])
        controls[side]['low'] = [[0, -20], [lo, -20], [mid, -3], [hi, 0], [1, 0]] if incoming else [
            [0, 0], [lo, 0], [mid, -3], [hi, -20], [1, -20]]


def propose(a, b, edit=None, *, expand=False, stems=False):
    edit = edit or {}
    validate_choice('v2-stems' if stems else 'v2', edit)
    requested = edit.get('technique')
    keys_match = a.get('key') not in (None, 'Unknown') and a.get('key') == b.get('key')
    manual = ('automation' in edit and not requested) or 'preset' in edit
    request = edit if manual else {**edit, 'preset': 'phrase-handoff'}
    lookup = [{k: [row['start'] for row in e[k]] for k in ('features', 'vocals')} for e in (a, b)]
    ending = edit.get('vocal_ending', a.get('vocal_ending'))
    result = []
    contexts = [Context(track) for track in (a, b)] if not manual else None
    for c in candidates(a, b, request, expand=expand, contexts=contexts):
        musical = 0.
        if not manual:
            if c['bars'] < 4 and 'bars' not in edit:
                continue
            positions = []
            for bar in range(1, c['bars']):
                i = bar*4
                if ending is not None and c['a_beats'][i-4] < ending:
                    continue
                ta, tb = c['a_beats'][i], c['b_beats'][i]
                if ((ending is None and contexts[0].ongoing(ta)) or contexts[1].ongoing(tb)):
                    continue
                distance = 0.
                for side, track, index in zip('ab', (a, b), lookup):
                    grid = c[side+'_beats']
                    if not clear(track['vocals'], index['vocals'], grid[i-4], grid[i+4]):
                        break
                    distance += min([1.] + [abs(grid[i]-s['time'])/8 for s in track['sections'] if 'time' in s])
                else:
                    sections = [contexts[0].at(ta), contexts[1].at(tb)]
                    options = eligible(c, i, sections, contexts, ending, stems,
                                       lambda: clear(b['vocals'], lookup[1]['vocals'],
                                                     c['b_cue'], c['b_beats'][i+4]), keys_match)
                    if requested and requested not in options:
                        continue
                    score = rank(*sections)
                    edge = distance/2 + .35*abs(bar/c['bars']-.5)
                    positions.append((edge*WEIGHTS['boundary'] + score*WEIGHTS['musical'],
                                      bar, edge, score, sections, options))
            if not positions:
                continue
            _, bar, boundary, musical, sections, options = min(positions)
            i = bar*4
            exchange(c, bar, ending is not None)
            validate_automation(c['automation'])
            c['phrase'] = {'bar': bar, 'gap_beats': 8, 'threshold': .2,
                           'sections': sections,
                           'shared_periods': sorted(set(sections[0]['periods']) & set(sections[1]['periods'])),
                           'exchange_times': [c['a_beats'][i], c['b_beats'][i]]}
            c['scores'] = costs(a, b, c, lookup)
        else:
            boundary = 0.
            c['phrase'] = {'manual': True}
        c['scores'].update(boundary=boundary, musical=musical, short=float(c['bars'] < 8))
        c['cost'] = sum(c['scores'][k]*v for k, v in WEIGHTS.items())
        c.pop('id')
        c['id'] = digest(c)[:24]
        if not manual:
            c['technique_options'] = options
        result.append(c)
    return sorted(result, key=lambda c: (c['cost'], c['id']))


def inspect_mix(plan, path, audit):
    with sf.SoundFile(path) as audio:
        for join, check in zip(plan['joins'], audit['joins'], strict=True):
            frames = np.rint((join['start']+np.asarray(join['output_beats']))*audio.samplerate).astype(int)
            audio.seek(frames[0])
            levels = []
            for count in np.diff(frames):
                block = audio.read(int(count), always_2d=True)
                if len(block) != count or not np.isfinite(block).all():
                    raise ValueError('Invalid rendered transition audio')
                levels.append(float(10*np.log10(max(1e-12, np.mean(block**2)))))
            median = float(np.median(levels))
            # Two consecutive beats outside the envelope avoid flagging a single accent.
            low = min(max(x, y) for x, y in zip(levels, levels[1:]))
            high = max(min(x, y) for x, y in zip(levels, levels[1:]))
            check['levels'] = dict(beat_dbfs=levels, median_dbfs=median, version='stereo-1')
            if low < max(-65, median-12) or high > median+8:
                check['status'] = audit['status'] = 'levels'


def remember_failures(windows, join, audit):
    for check in audit.get('checks', []):
        if check['stage'] == 'original' and check['status'] != 'aligned':
            side = check['side']
            windows.setdefault(audit['join'], set()).add((side, join[side+'_cue'], join[side+'_end']))
