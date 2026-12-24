"""V2 measurements on post-DSP decks and the summed float mix."""
from copy import deepcopy

import numpy as np
import soundfile as sf
from scipy.signal import butter, sosfilt

from .planner import digest, validate_automation
from .render import mix
from .v2 import inspect_mix

VERSION = 'render-quality-2'


def db(samples):
    return float(10*np.log10(max(1e-12, np.mean(samples**2))))


def measure(path, join, origin=0.):
    rows = []
    with sf.SoundFile(path) as file:
        rate = file.samplerate
        frames = np.rint((join['start']+np.asarray(join['output_beats']))*rate).astype(int)-round(origin*rate)
        # Match the actual sample offsets used to sum the decks.
        left = max(0, frames[0]-round(.2*rate))
        file.seek(left)
        signal = file.read(int(frames[-1]-left+2), always_2d=True)
        if len(signal) < frames[-1]-left-3 or not np.isfinite(signal).all():
            raise ValueError('Incomplete or nonfinite audio during quality evaluation')
        bass = sosfilt(butter(3, [35, 155], btype='bandpass', fs=rate, output='sos'), signal, axis=0)
        mids = sosfilt(butter(2, [300, 3000], btype='bandpass', fs=rate, output='sos'), signal, axis=0)
        bounds = np.maximum(0, frames-left)
        for start, end in zip(bounds, bounds[1:]):
            block = signal[start:end]
            low = bass[start:end]
            # Estimate the strongest low-frequency attack within 180 ms of the grid.
            length = round(.01*rate)
            chunks = low[:18*length]
            count = len(chunks)//length
            envelope = np.mean(chunks[:count*length].reshape(count, -1)**2, axis=1)
            attack = int(np.argmax(np.diff(envelope, prepend=0)))
            rows.append(dict(level=db(block), bass=db(low), mid=db(mids[start:end]), attack_ms=10*attack))
        jumps = [float(np.max(abs(signal[i]-signal[i-1]))) for i in (bounds[0], bounds[-1])
                 if 0 < i < len(signal)]
    return rows, max(jumps, default=0.)


def sustained(mask, length=2):
    return [i for i in range(len(mask)-length+1) if all(mask[i:i+length])]


def assess(join, rows, decks, jump, evidence):
    levels = np.array([row['level'] for row in rows])
    low = np.array([row['bass'] for row in rows])
    median = float(np.median(levels))
    warnings, issues = [], []
    a, b = decks
    low_median = float(np.median(low))
    conflicts, doubles, voices, dissonance = [], [], [], []
    for i, (one, two) in enumerate(zip(a, b, strict=True)):
        bass = max(one['bass'], two['bass'])
        shared = min(one['bass'], two['bass']) > max(-48, bass-8)
        if shared and low[i] > bass+4 and low[i] > low_median+3:
            conflicts.append(i)
        if shared and abs(one['attack_ms']-two['attack_ms']) >= 60:
            doubles.append(i)
        if min(one['level'], two['level']) < max(-50, median-15):
            continue
        mid_a, mid_b = [deck.get('mid', deck['level']) for deck in (one, two)]
        if min(mid_a, mid_b) < -55 or abs(mid_a-mid_b) > 10:
            continue
        vocal, pitches = [], []
        for side, track in zip('ab', evidence):
            time = (join[side+'_beats'][i]+join[side+'_beats'][i+1])/2
            row = next((v for v in track['vocals'] if v['start'] <= time < v['end']), None)
            if row and row.get('observed'):
                curve = join.get('stems', {}).get(side, {}).get('curves', {}).get('vocals')
                x = (join['output_beats'][i]+join['output_beats'][i+1])/(2*join['duration'])
                gain = np.interp(x, *np.asarray(curve).T) if curve else 1.
                vocal.append(row['prominence']*gain)
            feature = next((f for f in track['features'] if f['start'] <= time < f['end']), {})
            if 'chroma' in feature:
                pitches.append(np.asarray(feature['chroma']))
        if len(vocal) == 2 and min(vocal) >= .35:
            voices.append(i)
        if len(pitches) == 2:
            scale = np.linalg.norm(pitches[0])*np.linalg.norm(pitches[1])
            if scale > 1e-6 and np.dot(*pitches)/scale < .25:
                dissonance.append(i)
    for key, mask in [('energy dip', levels < max(-65, median-12)),
                      ('level surge', levels > median+8),
                      ('bass buildup', np.isin(np.arange(len(rows)), conflicts))]:
        starts = sustained(mask)
        if starts:
            issues.append(dict(kind=key, beats=sorted(set(starts+[i+1 for i in starts]))))
    if jump > .6:
        issues.append(dict(kind='abrupt edge', beats=[]))
    for key, indices in [('possible double kicks', doubles), ('possible vocal overlap', voices),
                         ('contrasting pitch profiles', dissonance)]:
        if len(indices) >= 2:
            warnings.append(dict(kind=key, beats=indices))
    stems = join.get('stems', {}).values()
    suspect = sorted({i for s in stems for i in s.get('residual_beats', [])})
    if suspect or any(s['residual_rms'] > .04 for s in stems):
        warnings.append(dict(kind='high separation residual', beats=suspect))
    return dict(version=VERSION, issues=issues, warnings=warnings, edge_jump=jump,
                beat_bass_dbfs=low.tolist(), deck_beats=decks)


def render_checked(plan, paths, settings, work, live, timing, evidence):
    decks = [[] for _ in plan['joins']]
    def capture(index, path):
        for j in (index-1, index):
            if 0 <= j < len(decks):
                rows, _ = measure(path, plan['joins'][j], plan['tracks'][index]['start'])
                decks[j].append(rows)
    mixed = mix(plan, paths, settings, work, live, capture=capture)
    audit = deepcopy(timing)
    inspect_mix(plan, mixed, audit)
    for i, (join, check) in enumerate(zip(plan['joins'], audit['joins'], strict=True)):
        rows, jump = measure(mixed, join)
        report = assess(join, rows, decks[i], jump, evidence[i:i+2])
        check['quality'] = report
        if report['issues']:
            check['status'] = audit['status'] = 'quality'
    return mixed, audit


def correction(join, check):
    issues = check['quality']['issues']
    phrase = join['phrase']
    if (not issues or phrase.get('manual') or phrase.get('custom_deck')
            or join.get('technique', {}).get('requested', 'auto') != 'auto'
            or any(issue['kind'] == 'abrupt edge' for issue in issues)):
        return False
    beats = np.asarray(join['output_beats'])/join['duration']
    controls = deepcopy(join['automation'])
    for kind, name, delta in [('level surge', 'gain', -4), ('energy dip', 'gain', 3),
                              ('bass buildup', 'low', -4)]:
        indices = [i for issue in issues if issue['kind'] == kind for i in issue['beats']]
        if not indices:
            continue
        # Ramp over half a beat on either side. Never change the solo endpoints.
        envelope = {0.: 0., 1.: 0.}
        for i in indices:
            if i-1 not in indices:
                envelope[float(beats[i])] = 0.
            envelope[float((beats[i]+beats[i+1])/2)] = delta
            if i+1 not in indices:
                envelope[float(beats[i+1])] = 0.
        for deck in controls.values():
            curve = deck[name]
            points = sorted(set(envelope) | {x for x, _ in curve})
            if len(points) > 64:
                return False
            values = np.interp(points, *np.asarray(curve).T)
            change = np.interp(points, *np.asarray(sorted(envelope.items())).T)
            adjusted = np.minimum(1.5, values*10**(change/20)) if name == 'gain' else np.maximum(-24, values+change)
            deck[name] = [[x, float(y)] for x, y in zip(points, adjusted)]
    join['automation'] = validate_automation(controls)
    join['repair'] = dict(version=VERSION, original_id=join.pop('id'), issues=issues)
    join['id'] = digest(join)[:24]
    return True


def level_pass(plan, paths, settings, work, live, timing, evidence):
    mixed, audit = render_checked(plan, paths, settings, work, live, timing, evidence)
    if audit['status'] != 'quality':
        return plan, mixed, audit
    trial = deepcopy(plan)
    changed = [i for i, (join, check) in enumerate(zip(trial['joins'], audit['joins'], strict=True))
               if correction(join, check)]
    if not changed:
        return plan, mixed, audit
    trial.pop('id')
    trial['id'] = digest(trial)
    # Only automation changed. Rebind the verified marker checks to the same decks and maps.
    markers = deepcopy(timing)
    markers['plan_id'] = trial['id']
    for i in changed:
        markers['joins'][i]['candidate_id'] = trial['joins'][i]['id']
    original = mixed.with_name('before-repair.wav')
    mixed.replace(original)
    candidate, revised = render_checked(trial, paths, settings, work, live, markers, evidence)
    accept = all(revised['joins'][i]['status'] == 'aligned' and
                 not ({w['kind'] for w in revised['joins'][i]['quality']['warnings']} -
                      {w['kind'] for w in audit['joins'][i]['quality']['warnings']})
                 for i in changed)
    for i in changed:
        before, after = audit['joins'][i], revised['joins'][i]
        chosen = after if accept else before
        chosen['repair'] = dict(accepted=accept, original_id=plan['joins'][i]['id'],
                                trial_id=trial['joins'][i]['id'], before=before['quality'],
                                after=after['quality'], original_levels=before['levels'],
                                trial_levels=after['levels'], original_curves=plan['joins'][i]['automation'],
                                trial_curves=trial['joins'][i]['automation'])
    if accept:
        original.unlink()
        return trial, candidate, revised
    original.replace(mixed)
    return plan, mixed, audit

BANDS = {'possible double kicks': 'low', 'possible vocal overlap': 'mid',
         'contrasting pitch profiles': 'mid'}


def risks(check):
    return {(w['kind'], i) for w in check['quality']['warnings'] if w['kind'] in BANDS
            for i in w['beats']}


def rebalance(join, check, depth):
    """Ease the supporting deck down before each conflict, keeping solo endpoints dry."""
    phrase = join['phrase']
    if (phrase.get('manual') or phrase.get('custom_deck') or 'bar' not in phrase
            or join.get('technique', {}).get('requested', 'auto') != 'auto'):
        return False
    offsets = np.asarray(join['output_beats'])/join['duration']
    groups = {}
    for kind, i in risks(check):
        side = 'b' if i < phrase['bar']*4 else 'a'
        groups.setdefault((side, BANDS[kind]), []).append(i)
    if not groups:
        return False
    controls = deepcopy(join['automation'])
    for (side, band), indices in groups.items():
        original = controls[side][band]
        # Merge nearby dips to avoid fast filter pumping.
        spans = []
        for i in sorted(set(indices)):
            if spans and i <= spans[-1][1]+2:
                spans[-1][1] = i+1
            else:
                spans.append([i, i+1])
        envelope = {0.:0., 1.:0.}
        for start, end in spans:
            envelope[float(offsets[max(0,start-1)])] = 0.
            envelope[float(offsets[min(len(offsets)-1,end+1)])] = 0.
            for k in (start,end):
                if 0 < k < len(offsets)-1:
                    envelope[float(offsets[k])] = -depth
        points = sorted(set(envelope) | {p[0] for p in original})
        if len(points)>64:
            return False
        values = np.interp(points, *np.asarray(original).T)
        gain = np.interp(points, *np.asarray(sorted(envelope.items())).T)
        controls[side][band] = [[x,float(max(-24,y))] for x,y in zip(points,values+gain)]
    join['automation'] = validate_automation(controls)
    join['rebalance'] = dict(version=VERSION, depth_db=depth, prior_id=join.pop('id'))
    join['id'] = digest(join)[:24]
    return True


def score(before, after):
    """Require fewer affected beats and limit collateral energy changes."""
    delta = np.asarray(after['levels']['beat_dbfs'])-before['levels']['beat_dbfs']
    low_delta = np.asarray(after['quality']['beat_bass_dbfs'])-before['quality']['beat_bass_dbfs']
    if (after['status'] != 'aligned' or not risks(after) < risks(before)
            or np.max(abs(delta)) > 3 or np.min(low_delta) < -5):
        return None
    return len(risks(after)) + float(np.mean(abs(delta)))/4


def evaluate(plan, paths, settings, work, live, timing, evidence):
    plan, mixed, audit = level_pass(plan, paths, settings, work, live, timing, evidence)
    if audit['status'] != 'aligned' or not any(map(risks, audit['joins'])):
        return plan, mixed, audit
    best, log = {}, {}
    original = mixed.with_name('before-rebalance.wav')

    def render(trial):
        trial.pop('id')
        trial['id'] = digest(trial)
        markers = deepcopy(timing)
        markers['plan_id'] = trial['id']
        for join, row in zip(trial['joins'], markers['joins'], strict=True):
            row['candidate_id'] = join['id']
        return render_checked(trial, paths, settings, work, live, markers, evidence)[1]

    for depth in (5, 10):
        trial = deepcopy(plan)
        changed = [i for i, join in enumerate(trial['joins'])
                   if rebalance(join, audit['joins'][i], depth)]
        if not changed:
            return plan, mixed, audit
        if depth == 5:
            mixed.replace(original)
        tested = render(trial)
        for i in changed:
            row = tested['joins'][i]
            value = score(audit['joins'][i], row)
            log.setdefault(i, []).append(dict(depth_db=depth, score=value, warnings=row['quality']['warnings'],
                                               issues=row['quality']['issues'], candidate_id=trial['joins'][i]['id']))
            if value is not None and (i not in best or value < best[i][0]):
                best[i] = value, trial['joins'][i]
    chosen = deepcopy(plan)
    for i, (_, join) in best.items():
        chosen['joins'][i] = join
    if best:
        final = render(chosen)
        if final['status'] != 'aligned' or any(score(audit['joins'][i], final['joins'][i]) is None for i in best):
            best.clear()
    if not best:
        original.replace(mixed)
        chosen, final = plan, audit
    else:
        original.unlink()
    for i, row in enumerate(final['joins']):
        prior = audit['joins'][i]
        if 'repair' in prior:
            row['repair'] = prior['repair']
        if i in log:
            row['rebalance'] = dict(trials=log[i], accepted=i in best, before=prior['quality']['warnings'],
                                    original_curves=plan['joins'][i]['automation'])
    return chosen, mixed, final
