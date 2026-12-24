"""Inspectable candidate costs and continuous variable-tempo playlist geometry."""
from copy import deepcopy
import hashlib
import json
import math
from bisect import bisect_right
import numpy as np

VERSION = 'playlist-plan-6'
WEIGHT_VERSION = 'playlist-costs-development-5'
WEIGHTS = dict(vocal_collision=.20, vocal_truncation=.18, structure=.06,
               harmony=.07, bass=.07, energy=.16, rhythm=.08, stretch=.07, omitted=.11)
BARS = (2, 4, 8, 16, 32)
GAIN_CURVES = {
    'early-entry': ([[0, 1], [.25, .85], [.55, .40], [1, 0]],
                    [[0, 0], [.25, .60], [.55, .90], [1, 1]]),
    'late-entry': ([[0, 1], [.45, .95], [.75, .55], [1, 0]],
                   [[0, 0], [.45, .15], [.75, .75], [1, 1]]),
    'phrase-handoff': ([[0, 1], [.33, 1], [.67, .15], [1, 0]],
                       [[0, 0], [.33, .12], [.67, .95], [1, 1]]),
}
PRESETS = ('blend', 'bass-swap', 'filter', *GAIN_CURVES, 'long-eq-blend', 'drop-swap')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def curve(points, position):
    return float(np.interp(position, [p[0] for p in points], [p[1] for p in points]))


def automation(preset, handoff=.5, ramp=.05):
    result = {}
    for side in ('a', 'b'):
        incoming = side == 'b'
        result[side] = {'gain': [[0, 0 if incoming else 1], [1, 1 if incoming else 0]],
                        'low': [[0, 0], [1, 0]], 'mid': [[0, 0], [1, 0]],
                        'high': [[0, 0], [1, 0]], 'hp': [[0, 20], [1, 20]],
                        'lp': [[0, 20000], [1, 20000]]}
        if preset in GAIN_CURVES:
            result[side]['gain'] = deepcopy(GAIN_CURVES[preset][1 if incoming else 0])
        if preset in ('bass-swap', 'drop-swap'):
            start, end = handoff-ramp, handoff+ramp
            result[side]['low'] = ([[0, -24], [start, -24], [end, 0], [1, 0]] if incoming
                                   else [[0, 0], [start, 0], [end, -24], [1, -24]])
            if preset == 'drop-swap':
                result[side]['gain'] = ([[0, 0], [start, .1], [end, 1], [1, 1]] if incoming
                                        else [[0, 1], [start, 1], [end, .15], [1, 0]])
        if preset == 'long-eq-blend':
            for band, cut, start, end in (('high', -10, .15, .55), ('mid', -9, .30, .75),
                                          ('low', -18, .48, .85)):
                result[side][band] = ([[0, cut], [start, cut], [end, 0], [1, 0]] if incoming
                                      else [[0, 0], [start, 0], [end, cut], [1, cut]])
        if preset == 'filter':
            result[side]['hp' if not incoming else 'lp'] = ([[0, 20], [1, 1500]] if not incoming
                                                          else [[0, 800], [1, 20000]])
    return result


def validate_automation(value):
    limits = {'gain': (0, 1.5), 'low': (-24, 12), 'mid': (-24, 12), 'high': (-24, 12),
              'hp': (20, 18000), 'lp': (40, 20000)}
    if not isinstance(value, dict) or set(value) != {'a', 'b'}:
        raise ValueError('Provide automation for both songs')
    for side in value.values():
        if not isinstance(side, dict) or set(side) != set(limits):
            raise ValueError('Provide gain, low, mid, high, hp and lp curves')
        for name, points in side.items():
            if not isinstance(points, list) or not 2 <= len(points) <= 64:
                raise ValueError('Each curve needs 2–64 points')
            last = -1
            for p in points:
                if (not isinstance(p, list) or len(p) != 2 or
                    any(type(x) not in (int, float) or not math.isfinite(x) for x in p) or
                    not last < p[0] <= 1 or not limits[name][0] <= p[1] <= limits[name][1]):
                    raise ValueError('Invalid automation point or range')
                last = p[0]
            if points[0][0] != 0 or points[-1][0] != 1:
                raise ValueError('Curves must cover the whole overlap')
    return value


def corrected_grid(timeline, correction):
    beats = np.asarray(timeline['beats']['times'], dtype=float)
    downs = np.asarray(timeline['downbeats']['times'], dtype=float)
    if correction:
        bpm = correction['bpm']; first = correction['first_downbeat']; phase = correction.get('bar_phase', 0)
        duration = timeline['duration_seconds']
        if correction.get('use_detected_intervals') and len(beats) >= 9:
            nearest = int(np.argmin(abs(beats-first)))
            original_period = float(np.median(np.diff(beats)))
            if not .85 <= original_period*bpm/60 <= 1.15:
                raise ValueError('Turn off detected intervals to correct a substantially different BPM')
            beats = first + (beats[nearest:]-beats[nearest])*(60/bpm/original_period)
        else:
            beats = np.arange(first, duration, 60 / bpm)
        anchors = correction.get('anchors', [])
        if anchors:
            if anchors[0][0] != 0:
                anchors = [[0, first], *anchors]
            if abs(anchors[0][1]-first) > 1e-6 or anchors[-1][0] >= len(beats) or anchors[-1][1] >= duration:
                raise ValueError('Local anchors must agree with the first downbeat and stay within the song')
            indices = np.array([a[0] for a in anchors], dtype=float)
            times = np.array([a[1] for a in anchors], dtype=float)
            shifts = times - beats[indices.astype(int)]
            beats += np.interp(np.arange(len(beats)), indices, shifts)
        beats = beats[(beats >= 0) & (beats < duration)]
        downs = beats[phase::4]
    if len(beats) < 9 or np.any(np.diff(beats) <= 0) or not np.isfinite(beats).all():
        raise ValueError('Beat grid needs correction: insufficient or nonmonotonic markers')
    return beats, downs


def evidence(record, correction=None):
    t = record['effective']; beats, downs = corrected_grid(t, correction)
    rows = t.get('vocal_activity', [])
    vocals = []
    for r in rows:
        ratio = r.get('vocal_ratio')
        # Low-level separation residuals may be leakage. The confidence is a
        # heuristic bounded below certainty, independent of vocal prominence.
        confidence = min(.8, .3+.5*ratio) if ratio is not None else None
        vocals.append({'start': r['start'], 'end': r['end'],
                       'prominence': min(1., max(0., ratio)) if ratio is not None else .5,
                       'confidence': confidence, 'observed': ratio is not None})
    events = []
    for a, b in zip(vocals, vocals[1:]):
        if a['observed'] and b['observed'] and (a['prominence'] >= .2) != (b['prominence'] >= .2):
            events.append({'time': b['start'], 'kind': 'onset' if b['prominence'] >= .2 else 'offset',
                           'confidence': min(a['confidence'], b['confidence']),
                           'meaning': 'Uncalibrated MDX estimate; leakage possible'})
    features = t.get('features', [])
    sync = []
    for start, end in zip(beats, beats[1:]):
        selected = [r for r in features if r['start'] < end and r['end'] > start]
        if not selected: continue
        weights = np.array([min(end, r['end']) - max(start, r['start']) for r in selected])
        row = {'start': float(start), 'end': float(end)}
        for key in ('rms', 'bass_rms', 'chroma'):
            row[key] = np.average([r[key] for r in selected], axis=0, weights=weights).tolist()
        row['spectral_change'] = float(np.linalg.norm(np.array(row['chroma']) - np.array(sync[-1]['chroma']))) if sync else 0.
        sync.append(row)
    ref = {'timeline_id': record['timeline_id'], 'revision': record['revision'], 'config': t.get('config'),
           'source_hash': t['content_hash'], 'correction': correction, 'version': VERSION}
    return {'id': digest(ref), 'reference': ref, 'duration': t['duration_seconds'], 'beats': beats.tolist(),
            'downbeats': downs.tolist(), 'bpm': float(60 / np.median(np.diff(beats))),
            'vocals': vocals, 'vocal_events': events, 'features': sync,
            'sections': t.get('sections', []), 'waveform': features,
            'vocal_ending': (correction or {}).get('vocal_ending'),
            'human_grid': bool(correction), 'key': key_name(sync)}


def key_name(rows):
    if not rows: return 'Unknown'
    chroma = np.mean([r['chroma'] for r in rows], axis=0)
    if not np.any(chroma):
        return 'Unknown'
    major = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
    minor = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
    choices = [(float(np.dot(chroma, np.roll(p / np.linalg.norm(p), i))), i, name)
               for p, name in ((major, 'major'), (minor, 'minor')) for i in range(12)]
    _, i, name = max(choices)
    return ['C', 'C♯', 'D', 'E♭', 'E', 'F', 'F♯', 'G', 'A♭', 'A', 'B♭', 'B'][i] + ' ' + name + ' (estimate)'


def trajectory(a, b):
    """Smoothstep beat-duration interpolation, including varying local source tempo."""
    da, db = np.diff(a), np.diff(b)
    if len(da) != len(db) or np.any(da <= 0) or np.any(db <= 0):
        raise ValueError('Invalid beat map')
    x = (np.arange(len(da)) + .5) / len(da)
    smooth = x*x*(3-2*x)
    durations = da*(1-smooth) + db*smooth
    return np.r_[0., np.cumsum(durations)]


def energy_profile(rows, starts, times, key='rms'):
    """Read measured beat RMS, leaving gaps and unavailable data unknown."""
    levels = []
    for time in times:
        index = bisect_right(starts, time)-1
        row = rows[index] if index >= 0 else {}
        levels.append(row.get(key, np.nan) if time < row.get('end', 0) else np.nan)
    return np.asarray(levels)


def cue_levels(track, starts, cue, offsets):
    beats = track['beats']
    right = bisect_right(beats, cue)
    neighbors = range(max(0, right-1), min(len(beats), right+1))
    anchor = min(neighbors, key=lambda index: abs(beats[index]-cue))
    shift = cue-beats[anchor]
    times = []
    for offset in offsets:
        index = anchor + math.floor(offset)
        if 0 <= index < len(beats)-1:
            times.append((beats[index]+beats[index+1])/2 + shift)
        else:
            times.append(float('-inf'))
    return energy_profile(track['features'], starts, times)


def bar_energy(track, starts, cue, bars):
    offsets = np.arange(bars[0]*4, bars[1]*4)+.5
    measured = cue_levels(track, starts, cue, offsets).reshape(-1, 4)
    return [float(np.median(bar)) if np.isfinite(bar).all() else None for bar in measured]


def outgoing_dip(track, starts, cue):
    previous, last, opening, following = bar_energy(track, starts, cue, (-2, 2))
    if None in (previous, last, opening, following):
        return 0.
    baseline = min(previous, last)
    return float(np.clip((baseline - max(opening, following))/max(baseline, 1e-6), 0, 1))


def incoming_readiness(track, starts, cue):
    levels = bar_energy(track, starts, cue, (0, 4))
    opening, following = levels[:2]
    if opening is None or following is None:
        return 0.
    peak = max(level for level in levels if level is not None)
    if peak <= 1e-6:
        return 0.
    return min(1., (.35*opening + .65*following)/peak)


def energy_handoff(a, b, c, lookup, x, ta, tb, ga, gb):
    before = cue_levels(a, lookup[0]['features'], c['a_cue'], np.arange(-4, 0)+.5)
    after = cue_levels(b, lookup[1]['features'], c['b_end'], np.arange(4)+.5)
    before = before[np.isfinite(before)]
    after = after[np.isfinite(after)]
    if not len(before) or not len(after):
        return 0.
    outgoing, incoming = np.median(before), np.median(after)
    scale = max(outgoing, incoming, 1e-6)
    ea = energy_profile(a['features'], lookup[0]['features'], ta)
    eb = energy_profile(b['features'], lookup[1]['features'], tb)
    valid = np.isfinite(ea) & np.isfinite(eb)
    level_change = abs(outgoing-incoming)/scale
    if not np.any(valid):
        return float(level_change)
    # Approximate the combined RMS of two independent sources after their faders.
    mixed = np.hypot(ea[valid]*ga[valid], eb[valid]*gb[valid])
    target = (1-x[valid])*outgoing + x[valid]*incoming
    continuity = np.mean(np.abs(mixed-target))/scale
    dip = outgoing_dip(a, lookup[0]['features'], c['a_cue'])
    readiness = incoming_readiness(b, lookup[1]['features'], c['b_cue'])
    # An outgoing dip is useful only when the incoming phrase is ready.
    return float(.20*level_change + .45*continuity + .25*(1-dip*readiness) + .10*(1-readiness))


def recipe_variants(presets, output, edit):
    if edit.get('automation') is not None:
        yield presets[0], None, deepcopy(edit['automation'])
        return
    bars = (len(output)-1)//4
    for preset in presets:
        if 'preset' not in edit and ((preset == 'long-eq-blend' and bars < 8)
                                     or (preset == 'drop-swap' and bars > 4)):
            continue
        if preset not in ('bass-swap', 'drop-swap'):
            yield preset, None, automation(preset)
            continue
        middle = bars//2
        for bar in range(max(1, middle-1), min(bars-1, middle+1)+1):
            beat = bar*4
            phase = float(output[beat]/output[-1])
            ramp = float(min(output[beat]-output[beat-1], output[beat+1]-output[beat])/output[-1]/2)
            yield preset, beat, automation(preset, phase, ramp)


def candidates(a, b, edit=None, *, expand=False, contexts=None):
    edit = edit or {}; options = []
    ab, bb = np.array(a['beats']), np.array(b['beats'])
    downbeat_indices = []
    for item, beats in ((a, ab), (b, bb)):
        downbeat_indices.append({int(np.argmin(abs(beats-time))) for time in item['downbeats']
                                 if len(beats) and np.min(abs(beats-time)) <= .08})

    def bar_consistency(side, start, count):
        predicted = set(range(start, start+count+1, 4))
        observed = {i for i in downbeat_indices[side] if start <= i <= start+count}
        return len(predicted & observed)/max(len(predicted | observed), 1)
    def starts(e, beats, lo, hi, manual):
        if manual is not None:
            # Exact user cue with a local grid translated to it, validated independently later.
            return [(int(np.argmin(abs(beats-manual))), float(manual))]
        indices = sorted(set(int(np.argmin(abs(beats-d))) for d in e['downbeats'] if lo <= d <= hi))
        if len(indices) > 18:
            sampled = {indices[i] for i in np.linspace(0, len(indices)-1, 12).astype(int)}
            side = 0 if e is a else 1
            rank = outgoing_dip if side == 0 else incoming_readiness
            feature_starts = lookup[side]['features']
            sampled.update(sorted(set(indices)-sampled,
                                  key=lambda i: (-rank(e, feature_starts, beats[i]), i))[:6])
            if contexts:
                context = contexts[side]
                def support(i):
                    row = context.at(beats[i])
                    return (.5*bool(row['periods']) + row['strength'], -i)
                sampled.update(sorted(set(indices)-sampled, key=support, reverse=True)[:4])
            indices = sorted(sampled)
        return [(i, float(beats[i])) for i in indices]
    lookup = [{key: [row['start'] for row in e[key]] for key in ('features', 'vocals')} for e in (a, b)]
    presets = [edit.get('preset', 'blend')] if 'automation' in edit or 'preset' in edit else PRESETS
    for expanded in ((True,) if expand else (False, True)):
        ast = starts(a, ab, a['duration']*(.6 if expanded else .75), a['duration'], edit.get('a_cue'))
        bst = starts(b, bb, 0, b['duration']*(.4 if expanded else .2), edit.get('b_cue'))
        for bars in ([edit['bars']] if 'bars' in edit else BARS):
            n = bars*4
            for ia, acue in ast:
                if ia+n >= len(ab): continue
                if 'a_cue' not in edit and bar_consistency(0, ia, n) < .72: continue
                aa = ab[ia:ia+n+1] - ab[ia] + acue
                if aa[-1] > a['duration']: continue
                for ib, bcue in bst:
                    if ib+n >= len(bb): continue
                    if 'b_cue' not in edit and bar_consistency(1, ib, n) < .72: continue
                    ba = bb[ib:ib+n+1] - bb[ib] + bcue
                    if ba[-1] > b['duration']: continue
                    output = trajectory(aa, ba)
                    for preset, handoff_beat, auto in recipe_variants(presets, output, edit):
                        ending = edit.get('vocal_ending', a.get('vocal_ending'))
                        if ending is not None:
                            if ending >= aa[-1] - 2: continue
                            hold = max(0., float(np.interp(ending, aa, output) / output[-1]))
                            if preset == 'drop-swap' and handoff_beat is not None:
                                if hold > auto['a']['gain'][1][0]:
                                    continue
                            elif hold > 0:
                                gain = auto['a']['gain']
                                auto['a']['gain'] = [[0, 1], [hold, 1], *[
                                    [hold+(1-hold)*x, y] for x, y in gain[1:-1]
                                ], [1, 0]]
                        choice = {'bars': bars, 'preset': preset, 'a_cue': acue, 'b_cue': bcue,
                                  'a_end': float(aa[-1]), 'b_end': float(ba[-1]),
                                  'a_beats': aa.tolist(), 'b_beats': ba.tolist(), 'output_beats': output.tolist(),
                                  'duration': float(output[-1]), 'automation': auto, 'expanded': expanded}
                        if handoff_beat is not None:
                            choice['handoff_beat'] = handoff_beat
                        choice['scores'] = costs(a, b, choice, lookup)
                        choice['cost'] = sum(choice['scores'][k]*v for k, v in WEIGHTS.items())
                        ratios = np.r_[np.diff(output)/np.diff(aa), np.diff(output)/np.diff(ba)]
                        choice['warnings'] = ['Large tempo change: audible stretching possible'] if max(ratios.max(), 1/ratios.min()) > 1.12 else []
                        choice['geometry_id'] = digest([choice['a_beats'], choice['b_beats']])[:24]
                        choice['id'] = digest(choice)[:24]; options.append(choice)
        if options: break
    return sorted(options, key=lambda c: (c['cost'], c['id']))


def rhythm_cost(a, b, candidate, lookup):
    a_beats, b_beats, output = (np.asarray(candidate[key])
                               for key in ('a_beats', 'b_beats', 'output_beats'))
    phase = (output[:-1]+output[1:])/(2*output[-1])
    gains = [np.interp(phase, *np.asarray(candidate['automation'][side]['gain']).T)
             for side in ('a', 'b')]
    shared = np.minimum(*gains)
    if not np.any(shared):
        return .3
    ratios = np.diff(a_beats)/np.diff(b_beats)
    # Global tempo difference has its own cost. Here we measure local drift
    # around that ratio, together with the bass accents on matching beats.
    drift = np.clip(abs(np.log(ratios/np.median(ratios)))/np.log(1.12), 0, 1)
    timing = np.average(drift, weights=shared)
    accents = [
        energy_profile(track['features'], index['features'], (beats[:-1]+beats[1:])/2, 'bass_rms')
        for track, index, beats in ((a, lookup[0], a_beats), (b, lookup[1], b_beats))
    ]
    valid = np.isfinite(accents).all(axis=0) & (shared > 0)
    if np.count_nonzero(valid) < 4:
        return float(.3 + .4*timing)
    accents = np.asarray(accents)[:, valid]
    scale = np.percentile(accents, 75, axis=1)
    if np.any(scale <= 1e-6):
        return float(.3 + .4*timing)
    relative = np.clip(accents / scale[:, None], 0, 2)
    if np.any(np.ptp(relative, axis=1) < .05):
        return float(.3 + .4*timing)
    mismatch = np.average(abs(relative[0]-relative[1])/2, weights=shared[valid])
    return float(.4*timing + .6*mismatch)


def costs(a, b, c, lookup=None):
    lookup = lookup or [{key: [row['start'] for row in e[key]] for key in ('features', 'vocals')} for e in (a, b)]
    x = np.linspace(0, 1, 33)
    def row_at(side, kind, time):
        index = bisect_right(lookup[side][kind], time)-1
        if index < 0:
            return {}
        row = (a, b)[side][kind][index]
        return row if time < row['end'] else {}
    def prominence(side, times):
        return np.array([row_at(side, 'vocals', t).get('prominence', .5) for t in times])
    def values(side, key):
        points = np.array(c['automation'][side][key])
        return np.interp(x, points[:, 0], points[:, 1])
    ta = np.interp(x*c['duration'], c['output_beats'], c['a_beats'])
    tb = np.interp(x*c['duration'], c['output_beats'], c['b_beats'])
    va, vb = prominence(0, ta), prominence(1, tb)
    ga, gb = values('a', 'gain'), values('b', 'gain')
    fa, fb = row_at(0, 'features', c['a_cue']), row_at(1, 'features', c['b_cue'])
    ca, cb = np.array(fa.get('chroma', [0]*12)), np.array(fb.get('chroma', [0]*12))
    harmony = 1 - float(np.dot(ca, cb) / max(np.linalg.norm(ca)*np.linalg.norm(cb), 1e-8))
    bass_a, bass_b = fa.get('bass_rms', .05), fb.get('bass_rms', .05)
    bass = np.mean(np.maximum(0., ga*bass_a*10**(values('a', 'low')/20) +
                      gb*bass_b*10**(values('b', 'low')/20) - max(bass_a, bass_b)) /
                     max(bass_a, bass_b, 1e-6))
    if 'handoff_beat' in c:
        beat = c['handoff_beat']
        a_grid, b_grid = c['a_beats'], c['b_beats']
        a_mid = (a_grid[beat-1]+a_grid[beat])/2
        b_mid = (b_grid[beat]+b_grid[beat+1])/2
        outgoing = row_at(0, 'features', a_mid).get('bass_rms')
        incoming = row_at(1, 'features', b_mid).get('bass_rms')
        if outgoing is not None and incoming is not None:
            level_jump = abs(outgoing-incoming)/max(outgoing, incoming, 1e-6)
            bass = .5*bass + .5*level_jump
    boundaries = [r.get('time', r.get('start', 0)) for r in a['sections']]
    structural = min([abs(c['a_cue']-t)/16 for t in boundaries] or [1])
    return {k: float(np.clip(v, 0, 1)) for k, v in dict(
        vocal_collision=np.mean(np.minimum(va*ga, vb*gb)),
        vocal_truncation=np.sum(va[1:]*np.maximum(0, -np.diff(ga))), structure=structural,
        harmony=harmony, bass=bass, energy=energy_handoff(a, b, c, lookup, x, ta, tb, ga, gb),
        rhythm=rhythm_cost(a, b, c, lookup),
        stretch=abs(math.log(a['bpm']/b['bpm']))/math.log(2),
        omitted=((a['duration']-c['a_end'])/a['duration']+c['b_cue']/b['duration'])/2).items()}


def joint_plan(evidences, edits=None, excluded=None, pools=None, diagnostic=None, *, engine='classic', failed_windows=None, reference_tips=None):
    propose = candidates
    if engine in ('v2', 'v2-stems'):
        from .v2 import propose, WEIGHTS as v2_weights
        if engine == 'v2-stems':
            from .v2 import propose_stems as propose
    elif engine != 'classic':
        raise ValueError('Unknown playlist engine')
    edits = edits or {}; excluded = excluded or {}; diagnostic = diagnostic or {}
    pools = pools if pools is not None else {}
    pairs = list(zip(evidences, evidences[1:]))

    if reference_tips is not None:
        from .learning import rerank, WEIGHT
        if engine == 'classic' or len(reference_tips) != len(pairs):
            raise ValueError('Reference recommendations must match the V2 playlist')

    def options(i, expand):
        use_model = reference_tips is not None and not edits.get(str(i))
        key = (i, expand, digest(reference_tips[i])) if use_model else (i, expand)
        if key not in pools:
            pools[key] = propose(*pairs[i], edits.get(str(i)), expand=expand)
            if use_model:
                rerank(pools[key], reference_tips[i], *pairs[i])
        return pools[key]

    def solve(allow_expansion):
        # A candidate's future compatibility depends only on its incoming
        # source end. Sweep compatible predecessors in time order so a cheap
        # handoff cannot hide the only continuous path further down the list.
        states = [((0, 0.), (), -math.inf)]
        for i in range(len(pairs)):
            pool = options(i, False)
            if allow_expansion or i in diagnostic:
                pool = [*pool, *options(i, True)]
            geometries = {}
            for candidate in pool:
                geometry = candidate['geometry_id']
                if i in diagnostic:
                    if geometry != diagnostic[i]:
                        continue
                elif geometry in excluded.get(i, ()):
                    continue
                score = (candidate['expanded'], candidate['cost'], candidate['id'])
                prior = geometries.get(geometry)
                if prior is None or score < (prior['expanded'], prior['cost'], prior['id']):
                    geometries[geometry] = candidate
            states.sort(key=lambda state: state[2])
            next_states = []
            best = None
            preceding = 0
            for candidate in sorted(geometries.values(), key=lambda c: (c['a_cue'], c['id'])):
                while preceding < len(states) and states[preceding][2]+.01 <= candidate['a_cue']:
                    state = states[preceding]
                    if best is None or state[0] < best[0]:
                        best = state
                    preceding += 1
                if best is not None:
                    (expanded, cost), path, _ = best
                    # A different partner cannot repair missing original beat evidence.
                    repeat = any((side, candidate[side+'_cue'], candidate[side+'_end']) in
                                 (failed_windows or {}).get(i, ()) for side in 'ab')
                    next_states.append(((expanded+candidate['expanded'], cost+candidate['cost']+int(repeat)),
                                        (*path, candidate), candidate['b_end']))
            if not next_states:
                return None, i
            states = next_states
        return min(states, key=lambda state: state[0])[1], None

    joins, failure = solve(False)
    if joins is None:
        joins, failure = solve(True)
    if joins is None and engine in ('v2', 'v2-stems'):
        requested = edits.get(str(failure), {}).get('technique')
        if requested:
            from .techniques import LIBRARY
            label, hint = LIBRARY[requested]
            raise ValueError(f'Transition {failure+1} has no safe placement for {label}. {hint} Check cues and vocal gaps.')
        raise ValueError(f'Transition {failure+1} has no remaining continuous V2 placement. Check vocal gaps, beat grids and cue positions.')
    if joins is None:
        raise ValueError(f'Transition {failure+1} needs grid/cue correction; no continuous beatmatched placement')
    joins = deepcopy(list(joins))
    if engine in ('v2', 'v2-stems'):
        from .techniques import perform
        history = []
        for i, join in enumerate(joins):
            if 'technique_options' in join:
                edit = edits.get(str(i), {})
                perform(join, edit.get('technique'), edit.get('automation'), tuple(history))
            if join.get('technique'):
                history.append(join['technique']['applied'])
    tracks = []; cursor = 0.
    for i, e in enumerate(evidences):
        previous = joins[i-1] if i else None
        following = joins[i] if i < len(joins) else None
        source_in = previous['b_cue'] if previous else 0.
        source_out = following['a_end'] if following else e['duration']
        anchors = [[source_in, 0.]]
        if previous:
            anchors = [[s, o] for s, o in zip(previous['b_beats'], previous['output_beats'])]
        if following:
            local_start = anchors[-1][1] + following['a_cue'] - anchors[-1][0]
            anchors += [[s, local_start+o] for s, o in zip(following['a_beats'], following['output_beats'])
                        if s > anchors[-1][0]+1e-7]
            following['start'] = cursor+local_start
        if source_out > anchors[-1][0]:
            anchors.append([source_out, anchors[-1][1]+source_out-anchors[-1][0]])
        tracks.append({'index': i, 'evidence_id': e['id'], 'source_in': source_in, 'source_out': source_out,
                       'start': cursor, 'duration': anchors[-1][1], 'map': anchors,
                       'grid_confirmed': e.get('human_grid', False)})
        if following: cursor = following['start']
    result = {'version': VERSION, 'weights_version': WEIGHT_VERSION, 'weights': WEIGHTS,
              'tracks': tracks, 'joins': joins, 'duration': tracks[-1]['start']+tracks[-1]['duration'],
              'evidence_ids': [e['id'] for e in evidences], 'validation': {'status': 'pending'}}
    if engine in ('v2', 'v2-stems'):
        result.update(engine=engine, version='playlist-v2-3', weights_version='phrase-2', weights=v2_weights)
    if reference_tips is not None:
        result['weights'] = {**result['weights'], 'reference': WEIGHT}
        result['weights_version'] += '-reference-1'
        result['reference_tips'] = reference_tips
    validate_plan(result)
    result['id'] = digest(result)
    return result


def validate_plan(plan):
    for track in plan['tracks']:
        mapping = np.array(track['map'])
        if not np.isfinite(mapping).all() or np.any(np.diff(mapping, axis=0) <= 0):
            raise ValueError('Source/output anchors must increase strictly')
        if mapping[0, 0] != track['source_in'] or mapping[-1, 0] != track['source_out']:
            raise ValueError('Source continuity failed')
    for i, join in enumerate(plan['joins']):
        for side, track in (('a', plan['tracks'][i]), ('b', plan['tracks'][i+1])):
            mapped = np.interp(join[side+'_beats'], *np.array(track['map']).T) + track['start']
            if not np.allclose(mapped, np.array(join['output_beats'])+join['start'], atol=1e-6):
                raise ValueError('Beat maps disagree across the handoff')
    return plan

