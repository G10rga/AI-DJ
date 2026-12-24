"""Compare V2 with Spotify Mix on the same ordered song pairs.

Spotify's version comes from a recording the owner supplies, or from the owner
listening in Spotify. Nothing here connects to Spotify or records it.
"""
from collections import Counter
import math
from pathlib import Path
import subprocess

import numpy as np
from scipy.fft import irfft, next_fast_len, rfft

from .dj_stems import FPS, RATE, onsets

VERSION = 'spotify-benchmark-1'
HALF = 18.        # Seconds of music on each side of the handoff.
WINDOW = 400      # Onset frames per lookup, about 8 seconds.
STEP = 100
RATES = tuple(round(.94+.01*i, 2) for i in range(13))
REACH = 45.       # Seconds compared on each side of a possible handoff.
FOUND = .60       # Typical match needed to accept a song on its side.
ENOUGH = 10       # Song pairs before the page draws a conclusion.
NARROW = 32000    # Both clips pass through this rate: a sharp 16 kHz limit hides codec differences.


def envelope(path, settings, check=lambda: None):
    """Onset bands of a whole file, decoded in blocks to bound memory."""
    from .dj_stems import HOP
    process = subprocess.Popen([settings.ffmpeg, '-v', 'error', '-nostdin', '-i', str(path), '-vn', '-ac', '1',
                                '-ar', str(RATE), '-f', 'f32le', '-'], stdout=subprocess.PIPE)
    block, lead = 13000*HOP, 50*HOP
    parts, tail = [], np.zeros(0, dtype='float32')
    try:
        while True:
            check()
            raw = process.stdout.read(block*4)
            samples = np.concatenate([tail, np.frombuffer(raw[:len(raw)//4*4], '<f4')])
            last = len(raw) < block*4
            if len(samples) > lead or not parts:
                rows = onsets(samples).astype('float32')
                start = 25 if parts else 0
                parts.append(rows[start:] if last else rows[start:len(samples)//HOP-25])
            if last:
                break
            tail = samples[-lead:]
    finally:
        process.stdout.close()
        code = process.wait()
    if code:
        raise ValueError('Could not decode '+Path(path).name)
    result = np.concatenate(parts)
    if not np.isfinite(result).all():
        raise ValueError('Invalid decoded audio')
    return result


def match(recording, songs, check=lambda: None):
    """Best correlation of every recording window with any position and speed of each song."""
    size = next_fast_len(max(int(len(s)/RATES[0])+2 for s in songs)+WINDOW, real=True)
    prepared = []
    for song in songs:
        for rate in RATES:
            positions = np.arange(0, len(song)-1, rate)
            low = positions.astype(int)
            part = (positions-low)[:, None]
            warped = song[low]*(1-part)+song[low+1]*part
            if len(warped) < WINDOW:
                continue
            sums = np.vstack([np.zeros(warped.shape[1]), np.cumsum(warped, 0, dtype=float)])
            squares = np.concatenate([[0], np.cumsum((warped.astype(float)**2).sum(1))])
            variance = squares[WINDOW:]-squares[:-WINDOW]-((sums[WINDOW:]-sums[:-WINDOW])**2).sum(1)/WINDOW
            # Near-silent passages would otherwise divide by almost nothing.
            floor = .05*np.median(variance)+1e-9
            prepared.append((id(song), rfft(warped.astype('float32'), size, axis=0), np.sqrt(np.maximum(variance, floor))))
    starts = np.arange(0, len(recording)-WINDOW+1, STEP)
    scores = np.zeros((len(starts), len(songs)))
    for i, start in enumerate(starts):
        if i % 50 == 0:
            check()
        window = recording[start:start+WINDOW]
        window = window-window.mean(0)
        energy = float(np.sqrt((window**2).sum()))
        if energy < 1e-3:
            continue
        template = np.conj(rfft(window, size, axis=0))
        for identity, spectrum, deviation in prepared:
            values = irfft((spectrum*template).sum(1), size)[:len(deviation)]/deviation/energy
            k = next(j for j, s in enumerate(songs) if id(s) == identity)
            scores[i, k] = max(scores[i, k], float(values.max()))
    return (starts+WINDOW/2)/FPS, scores


def crossover(times, scores):
    """Moment where the first song stops explaining the recording and the second starts."""
    best = None
    for split in (times[:-1]+times[1:])/2:
        before = (times < split) & (times >= split-REACH)
        after = (times > split) & (times <= split+REACH)
        if min(before.sum(), after.sum()) < 5:
            continue
        lead = scores[:, 0]-scores[:, 1]
        value = lead[before].mean()-lead[after].mean()
        if best is None or value > best[0]:
            # The outer half of each side is least affected by the blend itself.
            solo = [float(np.median(np.sort(scores[side, k])[-max(3, side.sum()//2):])) for k, side in enumerate((before, after))]
            best = (float(value), float(split), solo)
    return best


def find(path, sources, settings, check=lambda: None):
    """Locate one ordered pair's handoff in the owner's recording, or say why not."""
    recording = envelope(path, settings, check)
    if len(recording)/FPS < 2*HALF+8:
        raise ValueError('Record at least 30 seconds before and after the transition.')
    songs = [envelope(s['path'], settings, check) for s in sources]
    best = crossover(*match(recording, songs, check))
    if best is None:
        raise ValueError('Record at least 30 seconds before and after the transition.')
    _, moment, solo = best
    missing = [s['name'] for s, value in zip(sources, solo) if value < FOUND]
    if missing:
        raise ValueError('Could not find '+' or '.join(missing)+' beside a transition in this recording. '
                         'Check the song order and that Spotify plays the same version.')
    if moment < HALF or len(recording)/FPS-moment < HALF:
        raise ValueError('The recording starts or stops too close to this transition. Record at least 30 seconds on each side.')
    return dict(seconds=moment, scores=solo)


def build():
    """V2's own versions. A changed engine starts a fresh tally."""
    from . import musical, planner, quality, render, techniques
    from .planner import digest
    return digest([m.VERSION for m in (musical, planner, quality, render, techniques)])[:12]


def is_mono(path):
    import soundfile as sf
    x = sf.read(path, dtype='float32')[0]
    if x.ndim == 1 or x.shape[1] == 1:
        return True
    side = float(((x[:, 0]-x[:, 1])**2).mean())
    return side < 1e-6*max(float((x**2).mean()), 1e-12)


def tidy(work):
    """Only the encoded clips and logs are worth keeping per comparison."""
    for path in work.rglob('*'):
        if path.suffix in ('.wav', '.f32', '.npy') and path.is_file():
            path.unlink()


def generate(store, job, owner, work, progress):
    """Render V2 once and, with a recording, cut the matching Spotify clip."""
    from scripts.setup_timeline import sha256
    from .jobs import Unmixable
    from .render import run_audio
    from .studio import finish, mix_clip
    payload, settings = job['payload'], store.settings
    sources = payload['sources']
    def check():
        if not store.live(job['id'], owner):
            raise ValueError('Cancelled or superseded')
    base = dict(build=build(), source_hashes=[s['content_hash'] for s in sources], blind=bool(payload.get('recording')))
    clips = []
    if payload.get('recording'):
        recording = Path(payload['recording'])
        if not recording.is_file() or sha256(recording) != payload['recording_hash']:
            raise ValueError('The Spotify recording is missing or changed. Add it again.')
        progress('Finding this transition in your recording', .02)
        found = find(recording, sources, settings, check)
        raw = work/'clip-spotify.wav'
        run_audio([settings.ffmpeg, '-v', 'error', '-nostdin', '-y', '-ss', str(found['seconds']-HALF), '-i', str(recording),
                   '-t', str(2*HALF), '-vn', '-ac', '2', '-ar', '44100', '-c:a', 'pcm_f32le', str(raw)])
        clips.append(dict(label='Spotify Mix', side='spotify', found=found, raw=raw))
    project = dict(sources=sources, revision=1, engine='v2-stems', grids={}, transitions={})
    try:
        clip = mix_clip(store, job, owner, project, work, 'v2', lambda text, f: progress(text, .1+.8*f), unverified=True)
    except Unmixable as exc:
        # A pair V2 cannot mix counts against it instead of disappearing.
        tidy(work)
        return dict(base, unplaced=str(exc), clips=[])
    clips.append(dict(clip, label='AI-DJ V2', side='v2', verified=clip['audit']['status'] == 'aligned'))
    progress('Matching playback levels', .93)
    filters = [f'aresample={NARROW}', 'aresample=44100'] if base['blind'] else []
    if base['blind'] and any(is_mono(c['raw']) for c in clips):
        filters.append('pan=stereo|c0=.5*c0+.5*c1|c1=.5*c0+.5*c1')
    finish(clips, work, settings, filters)
    tidy(work)
    return dict(base, clips=clips)


def wilson(wins, n, z=1.645):
    if not n:
        return None
    p, d = wins/n, 1+z*z/n
    middle, half = (p+z*z/(2*n))/d, z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))/d
    return [middle-half, middle+half]


def summary(rows):
    """rows: (result, verdict or None), oldest first. One latest outcome per ordered pair and method."""
    current, older = build(), 0
    latest = {}
    for result, verdict in rows:
        if verdict is None and not result.get('unplaced'):
            continue
        if result['build'] != current:
            older += 1
            continue
        latest[(tuple(result['source_hashes']), result['blind'])] = (result, verdict)
    out = dict(older=older, enough=ENOUGH)
    for name, blind in (('blind', True), ('sighted', False)):
        chosen = [v for (_, b), v in latest.items() if b == blind]
        unverified = dict(pairs=0, level=0)
        counts = dict(v2=0, spotify=0, good=0, bad=0, unplaced=0)
        tags = dict(v2=Counter(), spotify=Counter())
        techniques = {}
        for result, verdict in chosen:
            if verdict is None:
                counts['unplaced'] += 1
                continue
            sides = [c['side'] for c in result['clips']]
            sides += ['spotify']*(2-len(sides))
            choice = verdict['choice']
            outcome = sides['ab'.index(choice)] if choice in ('a', 'b') else choice
            counts[outcome] += 1
            for slot, side in zip('ab', sides):
                tags[side].update(verdict['tags'][slot])
            mine = next(c for c in result['clips'] if c['side'] == 'v2')
            if mine.get('verified') is False:
                unverified['pairs'] += 1
                unverified['level'] += outcome != 'spotify'
            join = mine['plan']['joins'][0]
            row = techniques.setdefault(join['technique']['label'], dict(pairs=0, lost=0))
            row['pairs'] += 1
            row['lost'] += outcome == 'spotify'
        n = len(chosen)
        level = counts['v2']+counts['good']+counts['bad']
        out[name] = dict(counts, unverified=unverified, pairs=n, level=level, interval=wilson(level, n),
                         weaknesses=[dict(tag=t, v2=k, spotify=tags['spotify'][t]) for t, k in tags['v2'].most_common()],
                         techniques=[dict(label=k, **v) for k, v in sorted(techniques.items(), key=lambda x: -x[1]['lost'])])
    return out
