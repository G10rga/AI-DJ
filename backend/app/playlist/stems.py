"""Four-source overlap automation for opt-in V2 projects."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf

from scripts.setup_timeline import sha256
from ..config import PROJECT_ROOT
from .planner import digest
from .render import RATE
from .techniques import shape_stems

CHECKPOINT = 'a004b2790d73ffeaa535db458a1a79b539dfdbafbccc31f275d07e632ebd7816'
SOURCES = ('drums', 'bass', 'other', 'vocals')


def controls(join, side):
    """Relative gains on the shared deck clock. Leave the solo endpoint dry."""
    beats = np.asarray(join['output_beats'])/join['duration']
    i = join['phrase']['bar']*4
    before, center, after = map(float, beats[[i-1, i, i+1]])
    if side == 'b':
        curves = dict(drums=[[0, 1.15], [center, 1], [1, 1]],
                      bass=[[0, .25], [before, .25], [after, 1], [1, 1]],
                    other=[[0, .65], [center, .88], [1, 1]],
                    vocals=[[0, 0], [before, 0], [after, 1], [1, 1]])
    else:
        curves = dict(drums=[[0, 1], [before, 1], [after, .42], [1, 0]],
                    bass=[[0, 1], [before, 1], [after, 0], [1, 0]],
                    other=[[0, 1], [center, .85], [1, 0]],
                    vocals=[[0, 1], [before, 1], [after, 0], [1, 0]])
    return shape_stems(join, side, curves, before, center, after)


def remix(dry, stems, curves):
    if stems.shape != (4, len(dry), 2) or not np.isfinite(stems).all():
        raise ValueError('Invalid HDemucs output')
    # Leave the separation residual in the deck. Unity gains reproduce the input exactly.
    out = dry.copy()
    x = np.linspace(0, 1, len(dry))
    for name, layer in zip(SOURCES, stems):
        gain = np.interp(x, *np.asarray(curves[name]).T)
        out += layer*(gain[:, None]-1)
    if not np.isfinite(out).all():
        raise ValueError('Nonfinite stem mix')
    return out


def residual_report(dry, layers, join):
    # Localize poor reconstruction without classifying musical transients as artifacts.
    residual = dry-layers.sum(0)
    bounds = np.rint(np.asarray(join['output_beats'])*RATE).astype(int)
    suspect = []
    for i, (lo, hi) in enumerate(zip(bounds, bounds[1:])):
        signal = float(np.mean(dry[lo:hi]**2))
        noise = float(np.mean(residual[lo:hi]**2))
        if noise > max(.02**2, .16*signal):
            suspect.append(i)
    return dict(residual_rms=float(np.mean(residual**2)**.5), residual_beats=suspect)


def runtimes(settings):
    """GPU first when it was set up, always followed by the CPU worker."""
    script = 'Scripts/python.exe' if os.name == 'nt' else 'bin/python'
    models = settings.data_root/'separation/models'
    gpu = settings.data_root/'separation/gpu-venv'/script
    cpu = settings.data_root/'timeline/venv'/script
    found = []
    if gpu.is_file() and all((models/f'hdemucs_high_gpu.{e}').is_file() for e in ('onnx', 'npz', 'json')):
        found.append(('scripts.playlist_stems_gpu', gpu))
    if cpu.is_file() and (models/'hdemucs_high_trained.pt').is_file():
        found.append(('scripts.playlist_stems', cpu))
    return found


def separate(clips, settings, work):
    """Write four float stems per clip and return the runtime that produced them."""
    choices = runtimes(settings)
    if not choices:
        raise ValueError('Install HDemucs and the timeline runtime for four-stem mixing')
    versions, request = work/'stem-versions.json', work/'separate.json'
    request.write_text(json.dumps(dict(clips=clips, sha256=CHECKPOINT, versions=str(versions),
        checkpoint=str(settings.data_root/'separation/models/hdemucs_high_trained.pt'))))
    for i, (module, runtime) in enumerate(choices):
        versions.unlink(missing_ok=True)
        try:
            subprocess.run([str(runtime), '-m', module, str(request)], cwd=PROJECT_ROOT, check=True, timeout=7200)
        except (subprocess.SubprocessError, OSError):
            # The GPU worker refuses to publish when it cannot match its reference.
            if i+1 == len(choices):
                raise
            print('GPU stem separation failed; continuing on the CPU', flush=True)
            continue
        worker = PROJECT_ROOT/(module.replace('.', '/')+'.py')
        return dict(worker=sha256(worker), runtime=json.loads(versions.read_text()))


def prepare(plan, paths, settings, work, live):
    clips = []
    for j, join in enumerate(plan['joins']):
        if join['phrase'].get('manual'):
            join['warnings'].append('Manual controls use stereo decks without automatic stem processing.')
            continue
        for offset, side in enumerate('ab'):
            idx = j+offset
            start = round((join['start']-plan['tracks'][idx]['start'])*RATE)
            frames = min(round(join['duration']*RATE), sf.info(paths[idx]).frames-start)
            if frames < round(join['duration']*RATE)-2:
                raise ValueError('Incomplete stem overlap')
            clips.append(dict(path=str(paths[idx]), start=start, frames=frames, index=idx, join=j,
                              side=side, output=str(work/f'stems-{j}-{side}.npy')))
    if not clips:
        return paths
    if not live():
        raise ValueError('Cancelled or superseded')
    used = separate(clips, settings, work)
    plan['separation'] = dict(model='hdemucs_high_trained', sha256=CHECKPOINT, mixer=sha256(Path(__file__)),
                              sources=list(SOURCES), **used)
    result = list(paths)
    for item in clips:
        if not live():
            raise ValueError('Cancelled or superseded')
        idx, side = item['index'], item['side']
        join = plan['joins'][item['join']]
        curves = controls(join, side)
        layer_path = Path(item['output'])
        layers = np.load(layer_path, allow_pickle=False)
        layer_path.unlink()
        if result[idx] == paths[idx]:
            folder = work/digest([plan['id'], plan['separation'], idx])
            folder.mkdir(exist_ok=True)
            result[idx] = folder/'deck.wav'
            shutil.copyfile(paths[idx], result[idx])
        with sf.SoundFile(result[idx], 'r+') as deck:
            deck.seek(item['start'])
            dry = deck.read(item['frames'], dtype='float32')
            audio = remix(dry, layers, curves)
            deck.seek(item['start'])
            deck.write(audio)
        join.setdefault('stems', {})[side] = dict(curves=curves, start=item['start'], frames=len(dry),
            **residual_report(dry, layers, join))
        if not join['phrase'].get('custom_deck'):
            join['automation'][side]['low'] = [[0, 0], [1, 0]]
    for join in plan['joins']:
        if 'stems' in join:
            join['proposal_id'] = join.pop('id')
            join['id'] = digest(join)[:24]
    plan.pop('id')
    plan['id'] = digest(plan)
    return result
