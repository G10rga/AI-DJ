"""Measure how a DJ recording moved between two known originals, stem by stem.

Everything here is an automatic estimate. It never edits a review, and it abstains
when the originals cannot be located or do not explain the recording.
"""
import hashlib
from functools import lru_cache
import math
from pathlib import Path
import subprocess

import numpy as np
from scipy.signal import fftconvolve

from scripts.setup_timeline import sha256
from ..timelines import canonical
from .planner import automation
from .stems import SOURCES, controls
from .techniques import LIBRARY, perform
from .v2 import exchange

VERSION = 'dj-stem-attribution-1'
ORIGIN = 'automatic_stem_estimate'
RATE, HOP = 11025, 220
FPS = RATE/HOP
CONTEXT = 12.         # Seconds of solo music on each side.
ALIGNED = .40         # Envelope correlation in the two best solo windows.
EXPLAINED = .40       # Median unexplained power, averaged over audible stems.
EDGES = np.geomspace(60, 5000, 29)
BANDS = np.geomspace(35, 14000, 33)
SHAPE = .16           # Largest accepted RMS gain error against a technique.
MARGIN = .012         # Required lead over the runner-up technique.
STEM_FPS = 50
PHASES = 4
NEAR = 1.5            # Reviewed cues are trusted within this distance.
MOVE_MARGIN = .08     # Extra correlation needed to leave that neighbourhood.


def decode(path, start, seconds, settings, rate=RATE, channels=1):
    """Exact-length excerpt; silence outside the file."""
    lead = max(0., -start)
    count = round(seconds*rate)
    out = np.zeros((count, channels), dtype='float32')
    if seconds > lead:
        raw = subprocess.run([settings.ffmpeg, '-v', 'error', '-nostdin', '-ss', str(max(0., start)), '-i', str(path),
                              '-t', str(seconds-lead), '-vn', '-ac', str(channels), '-ar', str(rate), '-f', 'f32le', '-'],
                             capture_output=True, check=True, timeout=300).stdout
        samples = np.frombuffer(raw, '<f4').reshape(-1, channels)
        offset = round(lead*rate)
        samples = samples[:count-offset]
        out[offset:offset+len(samples)] = samples
    if not np.isfinite(out).all():
        raise ValueError('Invalid decoded audio')
    return out


def onsets(samples):
    n = 1024
    x = np.pad(samples.reshape(-1), n//2)
    frames = np.lib.stride_tricks.sliding_window_view(x, n)[::HOP]*np.hanning(n)
    power = abs(np.fft.rfft(frames, axis=1))**2
    freqs = np.fft.rfftfreq(n, 1/RATE)
    bands = [power[:, (freqs >= a) & (freqs < max(b, a+11))].mean(1) for a, b in zip(EDGES, EDGES[1:])]
    level = np.log(np.stack(bands, 1)+1e-6)
    return np.maximum(np.diff(level, axis=0, prepend=level[:1]), 0)


def correlation(mix, source, rate):
    """Normalized match of mix against source played at rate, for every source start."""
    positions = np.arange(0, (len(source)-1)/rate)*rate
    low = np.floor(positions).astype(int)
    part = (positions-low)[:, None]
    warped = source[low]*(1-part)+source[np.minimum(low+1, len(source)-1)]*part
    n = len(mix)
    if len(warped) < n:
        return None
    template = mix-mix.mean(0)
    numerator = fftconvolve(warped, template[::-1], mode='valid', axes=0).sum(1)
    sums = np.vstack([np.zeros(warped.shape[1]), np.cumsum(warped, 0)])
    squares = np.concatenate([[0], np.cumsum((warped**2).sum(1))])
    variance = squares[n:]-squares[:-n]-((sums[n:]-sums[:-n])**2).sum(1)/n
    return numerator/np.sqrt(np.maximum(variance*(template**2).sum(), 1e-9))


def locate(recording, source, starts, guess, scale, load, *, reach=12.):
    """Agree on one offset and speed over the solo windows.

    House loops repeat. Four sub-hop phases keep an accidentally grid-aligned repeat
    from outscoring the true position. A distant repeat must then beat the reviewed
    neighbourhood by a clear margin.
    """
    windows = []
    for start in starts:
        if start < 0:
            continue
        origin = max(0., guess(start)-reach-2)
        audio = load(source, origin, CONTEXT*1.1+2*reach+4)
        windows.append((start, onsets(load(recording, start, CONTEXT)), origin,
                        [onsets(audio[k*HOP//PHASES:]) for k in range(PHASES)]))
    if not windows:
        return None
    lag = np.arange(-reach, reach+.001, HOP/RATE/PHASES)
    reference = windows[0][0]

    def scan(rate):
        parts = []
        for start, mix, origin, audio in windows:
            found = np.zeros(len(lag))
            for k, phase in enumerate(audio):
                scores = correlation(mix, phase, rate)
                if scores is None:
                    continue
                index = (guess(reference)+lag+(start-reference)*rate-origin-k*HOP/PHASES/RATE)/rate*FPS
                nearest = np.rint(index).astype(int)
                valid = (nearest >= 0) & (nearest < len(scores)) & (abs(index-nearest) <= .5/PHASES+.02)
                found = np.where(valid, np.maximum(found, scores[np.clip(nearest, 0, len(scores)-1)]), found)
            parts.append(found)
        # The furthest window may already contain the neighbouring transition.
        total = np.sort(parts, axis=0)[-2:].mean(0)
        return .8*total+.2*np.mean(parts, axis=0) if len(parts) > 2 else total

    zones = dict(near=abs(lag) <= NEAR, far=abs(lag) > NEAR)
    best = {}
    def consider(rate, names):
        total = scan(rate)
        for name in names:
            i = int(np.argmax(np.where(zones[name], total, -1.)))
            item = (float(total[i]), float(guess(reference)+lag[i]), float(rate))
            if name not in best or item[0] > best[name][0]:
                best[name] = item
    for rate in sorted({round(base*(1+x), 4) for base in (1., 1/scale) for x in np.arange(-.03, .0301, .0015)}):
        consider(rate, zones)
    # Small speed errors accumulate across the overlap, so refine both neighbourhoods.
    for name in zones:
        center = best[name][2]
        for x in np.arange(-.00125, .00126, .00025):
            consider(center*(1+x), (name,))
    moved = best['far'][0] > best['near'][0]+MOVE_MARGIN and best['far'][0] >= ALIGNED
    score, seconds, rate = best['far' if moved else 'near']
    return dict(score=score, mix_seconds=float(reference), source_seconds=seconds, rate=rate, moved=bool(moved),
                alternative_score=best['near' if moved else 'far'][0])


def at(mapping, seconds):
    return mapping['source_seconds']+(seconds-mapping['mix_seconds'])*mapping['rate']


def spectra(samples):
    """50 Hz band magnitudes of one separated stem."""
    x = np.pad(samples.mean(1), 2048)
    freqs = np.fft.rfftfreq(4096, 1/44100)
    groups = np.stack([(freqs >= a) & (freqs < max(b, a+11)) for a, b in zip(BANDS, BANDS[1:])], 1).astype('float32')
    frames = np.lib.stride_tricks.sliding_window_view(x, 4096)[::44100//STEM_FPS]
    window = np.hanning(4096)
    return np.concatenate([np.sqrt(abs(np.fft.rfft(frames[i:i+500]*window, axis=1))**2 @ groups)
                           for i in range(0, len(frames), 500)])


def nonnegative(a, b, y):
    aa, bb, ab, ay, by = (float((p*q).sum()) for p, q in ((a, a), (b, b), (a, b), (a, y), (b, y)))
    options = [(max(ay/max(aa, 1e-20), 0), 0.), (0., max(by/max(bb, 1e-20), 0))]
    determinant = aa*bb-ab*ab
    if determinant > 1e-9*aa*bb:
        both = ((ay*bb-by*ab)/determinant, (by*aa-ay*ab)/determinant)
        if min(both) >= 0:
            options.append(both)
    errors = [float(((y-g[0]*a-g[1]*b)**2).sum()) for g in options]
    i = int(np.argmin(errors))
    return options[i], errors[i]/max(float((y*y).sum()), 1e-20)


def gains(mix, outgoing, incoming, seconds, beat, start, end):
    """Per-beat stem gains, 1 = that deck's own solo level. NaN = silent in the original."""
    width = round(2*beat*STEM_FPS)
    count = min(mix.shape[1], outgoing.shape[1], incoming.shape[1])
    centers = np.arange(width/2, count-width/2, beat*STEM_FPS)
    times = seconds+centers/STEM_FPS
    result = np.full((4, len(times), 2), np.nan)
    error = np.full((4, len(times)), np.nan)
    totals = [max(float(np.sqrt((x.sum(0)**2).mean())), 1e-12) for x in (outgoing, incoming)]
    for s in range(4):
        whole = np.sqrt((mix[s]**2).mean(0))
        weight = 1/np.maximum(whole, 1e-3*np.sqrt((mix[s]**2).mean())+1e-9)
        decks = [outgoing[s]*weight, incoming[s]*weight]
        for i, center in enumerate(centers):
            part = slice(int(center-width/2), int(center+width/2))
            result[s, i], error[s, i] = nonnegative(decks[0][part], decks[1][part], mix[s][part]*weight)
        for d, (zone, raw) in enumerate(((times < start, outgoing[s]), (times > end, incoming[s]))):
            level = np.array([np.sqrt((raw[int(c-width/2):int(c+width/2)]**2).mean()) for c in centers])
            quiet = level < .12*totals[d]
            solo = result[s, zone & ~quiet, d]
            result[s, :, d] = result[s, :, d]/np.median(solo) if len(solo) >= 3 and np.median(solo) > 1e-6 else np.nan
            result[s, quiet, d] = np.nan
        audible = np.isfinite(result[s]).any(1)
        error[s, ~audible] = np.nan
    return times, np.clip(result, 0, 2), error


def handoff(times, g):
    """Single best step between decks over every audible stem."""
    present = np.nan_to_num(np.minimum(g, 1))
    total = present.sum(2)
    share = np.where(total > .15, present[:, :, 1]/np.maximum(total, 1e-9), np.nan)
    known = np.isfinite(share).any(0)
    if known.sum() < 8:
        return None
    mean = np.nanmean(share[:, known], 0)
    clock = times[known]
    losses = [float((mean[:i]**2).sum()+((1-mean[i:])**2).sum()) for i in range(len(mean)+1)]
    i = int(np.argmin(losses))
    return float(clock[i]) if 0 < i < len(mean) else None


@lru_cache(maxsize=512)
def performance(technique, bars, bar):
    """Exact stem gains V2 performs for this technique, on [0, 1] of the overlap."""
    c = dict(id='template', bars=bars, duration=bars*4., output_beats=[float(i) for i in range(bars*4+1)],
             automation=automation('phrase-handoff'), technique_options={technique: ''},
             phrase=dict(bar=bar, sections=[dict(role='unknown')]*2))
    exchange(c, bar, technique == 'vocal')
    perform(c, technique)
    x = np.linspace(0, 1, bars*8+1)
    out = np.empty((4, len(x), 2))
    for d, side in enumerate('ab'):
        deck, stems = c['automation'][side], controls(c, side)
        def at_x(points):
            return np.interp(x, *np.asarray(points, dtype=float).T)
        mid, high = (10**(at_x(deck[k])/20) for k in ('mid', 'high'))
        # Four-stem mixes move bass by stem gain; the low shelf is bypassed.
        tone = dict(drums=(mid+high)/2, bass=1., other=mid, vocals=mid)
        for s, name in enumerate(SOURCES):
            out[s, :, d] = at_x(deck['gain'])*at_x(stems[name])*tone[name]
    return x, np.clip(out, 0, 1)


def expected(technique, bars, bar, offsets):
    """Performance sampled at beats relative to its bass exchange, solo outside."""
    x, curves = performance(technique, bars, bar)
    position = np.asarray(offsets)/(bars*4)+bar/bars
    out = np.empty((4, len(position), 2))
    for s in range(4):
        out[s, :, 0] = np.interp(position, x, curves[s, :, 0], left=1, right=0)
        out[s, :, 1] = np.interp(position, x, curves[s, :, 1], left=0, right=1)
    # The measurement itself averages two beats.
    padded = np.pad(out, ((0, 0), (1, 1), (0, 0)), mode='edge')
    return (padded[:, :-2]+2*padded[:, 1:-1]+padded[:, 2:])/4


def possible(times, g, moment, beat, keys_match, roles):
    """Techniques whose musical requirement is actually present here."""
    near = abs(times-moment) <= 8*beat
    before = (times < moment) & (times > moment-16*beat)
    outgoing, incoming = g[3, :, 0], g[3, :, 1]
    names = ['exchange', 'progressive', 'percussion']
    if (np.nan_to_num(outgoing[before]) >= .5).sum() >= 6 and (np.nan_to_num(incoming[near]) >= .3).sum() <= 2:
        names.append('vocal')
    if keys_match:
        names.append('harmonic')
    if roles[0] in ('breakdown', 'build') and roles[1] == 'drop':
        names.append('breakdown')
    return names


def classify(times, g, beat, moment, *, keys_match=False, roles=(None, None)):
    """Closest V2 performance to the measured gains, or an explained abstention."""
    offsets = (times-moment)/beat
    observed = np.minimum(g, 1)
    known = np.isfinite(observed)
    counts = known.any(2).sum(1)
    if counts[[0, 2]].min() < 16 and counts[1] < 16:
        return dict(technique=None, reason='Too little of either song is audible to compare techniques.', fits={})
    def error(model):
        # Every audible stem and deck counts equally.
        parts = [np.mean((observed[s, k, d]-model[s, k, d])**2) for s in range(4) for d in range(2)
                 if (k := known[s, :, d]).sum() >= 6]
        return float(np.sqrt(np.mean(parts)))
    shifts = np.arange(-8, 8.01, 1.)
    step = min(error(np.stack([np.tile(offsets < q, (4, 1)), np.tile(offsets >= q, (4, 1))], 2).astype(float)) for q in shifts)
    eligible = possible(times, g, moment, beat, keys_match, roles)
    fits, rivals = {}, {}
    # Vocal and section evidence is estimated too. A technique it rules out still
    # competes, so a missed requirement abstains instead of naming the runner-up.
    for name in dict.fromkeys((*eligible, 'vocal', 'breakdown')):
        target = fits if name in eligible else rivals
        for bars in (2, 4, 8, 16, 32):
            if bars < 4 and name != 'exchange' or bars < 8 and name in ('progressive', 'harmonic'):
                continue
            for bar in sorted({1, bars-1, *(min(bars-1, max(1, round(bars*f/8))) for f in range(1, 8))}):
                if bar < 2 and name in ('vocal', 'breakdown'):
                    continue  # Their lead-in needs a bar before the exchange.
                value, shift = min((error(expected(name, bars, bar, offsets-q)), float(q)) for q in shifts)
                if name not in target or value < target[name]['error']:
                    target[name] = dict(error=value, bars=bars, exchange_bar=bar, shift_beats=shift)
    ranked = sorted(fits, key=lambda k: fits[k]['error'])
    first = ranked[0]
    base = dict(fits=fits, step_error=step, bars=fits[first]['bars'])
    if step < SHAPE and step <= fits[first]['error']:
        return dict(base, technique='cut', bars=0, reason='One song replaces the other almost at once.')
    if fits[first]['error'] > SHAPE:
        return dict(base, technique=None, reason='The movement does not resemble a V2 technique closely enough.')
    if len(ranked) > 1 and fits[ranked[1]]['error']-fits[first]['error'] < MARGIN:
        return dict(base, technique=None, reason=f'{LIBRARY[first][0]} and {LIBRARY[ranked[1]][0].lower()} fit about equally well.')
    rival = min(rivals, key=lambda k: rivals[k]['error'], default=None)
    if rival and rivals[rival]['error']-fits[first]['error'] < MARGIN:
        return dict(base, technique=None, reason=f'{LIBRARY[rival][0]} fits as well, but its musical requirement was not detected.')
    return dict(base, technique=first, reason=f'Closest to {LIBRARY[first][0].lower()} over about {fits[first]["bars"]} bars.')


def measure(mix, outgoing, incoming, seconds, beat, start, end, mappings, *, keys_match=False, roles=None):
    """Turn separated spectra on the recording clock into one abstaining estimate."""
    times, g, error = gains(mix, outgoing, incoming, seconds, beat, start, end)
    stems = [float(np.nanmedian(e)) for e in error if np.isfinite(e).sum() >= 8]
    unexplained = float(np.mean(stems)) if stems else 1.
    moment = handoff(times, g)
    base = dict(unexplained=unexplained, handoff=None, technique=None, fits={}, bars=None,
                curves=dict(seconds=[round(float(t), 3) for t in times],
                            **{name: [[None if not math.isfinite(v) else round(float(v), 3) for v in row] for row in g[s]]
                               for s, name in enumerate(SOURCES)}))
    if unexplained > EXPLAINED or moment is None:
        return dict(base, reason='These two originals do not explain the recording well enough.')
    base['handoff'] = dict(mix_seconds=moment, outgoing_seconds=at(mappings[0], moment),
                           incoming_seconds=at(mappings[1], moment))
    found = classify(times, g, beat, moment, keys_match=keys_match,
                     roles=roles(base['handoff']) if roles else (None, None))
    return {**base, **found}


def separate(clips, settings, work):
    """clips: name -> stereo 44.1 kHz array. Returns name -> four stem spectra."""
    import soundfile as sf
    from .stems import separate as run
    work = Path(work)
    items = []
    for name, samples in clips.items():
        path = work/(name+'.wav')
        sf.write(path, samples, 44100, subtype='FLOAT')
        items.append(dict(path=str(path), start=0, frames=len(samples), output=str(work/(name+'.npy'))))
    run(items, settings, work)
    result = {}
    for item, name in zip(items, clips):
        layers = np.load(item['output'], allow_pickle=False)
        result[name] = np.stack([spectra(layer) for layer in layers])
        del layers
        Path(item['output']).unlink()
        Path(item['path']).unlink()
    return result


def resample(stems, rate):
    """Put a deck's spectra on the recording clock."""
    count = int((stems.shape[1]-1)/rate)
    index = np.minimum(np.rint(np.arange(count)*rate).astype(int), stems.shape[1]-1)
    return stems[:, index]


def analyze_transition(recording, sources, decision, scales, tracks, settings, work):
    """One reviewed transition. Raises only for broken audio, otherwise abstains."""
    start, end = decision['mix_start'], decision['mix_end']
    def load(path, a, seconds):
        return decode(path, a, seconds, settings)
    maps = [locate(recording, sources[0]['path'], tuple(start-k*CONTEXT for k in (1, 2, 3)),
                   lambda t: decision['outgoing_source_in']+(t-start)/scales[0], scales[0], load),
            locate(recording, sources[1]['path'], tuple(end+k*CONTEXT for k in (0, 1, 2)),
                   lambda t: decision['incoming_source_out']+(t-end)/scales[1], scales[1], load)]
    result = dict(alignment=maps, technique=None, handoff=None, curves=None, fits={}, bars=None,
                  unexplained=None)
    if any(m is None or m['score'] < ALIGNED for m in maps):
        weak = ' and '.join(n for n, m in zip(('outgoing', 'incoming'), maps) if m is None or m['score'] < ALIGNED)
        return dict(result, reason=f'The {weak} song could not be located precisely beside this transition.')
    result['cue_shift_seconds'] = [at(maps[0], start)-decision['outgoing_source_in'],
                                   at(maps[1], end)-decision['incoming_source_out']]
    first, seconds = start-CONTEXT, end-start+2*CONTEXT
    clips = dict(mix=decode(recording, first, seconds, settings, 44100, 2))
    for name, source, mapping in zip(('outgoing', 'incoming'), sources, maps):
        clips[name] = decode(source['path'], at(mapping, first), seconds*mapping['rate'], settings, 44100, 2)
    spectra_ = separate(clips, settings, work)
    decks = [resample(spectra_[k], m['rate']) for k, m in zip(('outgoing', 'incoming'), maps)]
    from .musical import Context
    contexts = [Context(t) for t in tracks]
    def roles(h):
        return contexts[0].at(h['outgoing_seconds'])['role'], contexts[1].at(h['incoming_seconds'])['role']
    beat = 60/(tracks[1].get('bpm') or 124)/maps[1]['rate']
    keys = [t.get('key') for t in tracks]
    measured = measure(spectra_['mix'], *decks, first, beat, start, end, maps,
                       keys_match=keys[0] == keys[1] and keys[0] not in (None, 'Unknown'), roles=roles)
    return {**result, **measured}


def decision_hash(decision):
    return hashlib.sha256(canonical(decision).encode()).hexdigest()


def current(measurement, example, recording_hash):
    """Only an estimate for this exact review, recording and pair may be used."""
    return (measurement.get('version') == VERSION and measurement.get('label_origin') == ORIGIN
            and measurement.get('human_confirmed') is False
            and measurement.get('review_revision') == example['review_revision']
            and measurement.get('decision_hash') == decision_hash(example['decision'])
            and measurement.get('recording_hash') == recording_hash
            and measurement.get('source_hashes') == [s['content_hash'] for s in example['sources']])


def implementation():
    """The compared performances come from the engine, so its files count too."""
    here = Path(__file__).parent
    return [sha256(here/name) for name in ('dj_stems.py', 'techniques.py', 'v2.py', 'stems.py', 'planner.py')]
