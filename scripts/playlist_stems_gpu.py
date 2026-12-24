"""DirectML twin of playlist_stems. Exits nonzero unless this GPU reproduces the CPU reference."""
import hashlib
import json
from importlib.metadata import version
from pathlib import Path
import sys

import numpy as np
import onnxruntime as ort
import soundfile as sf

RATE = 44100
SAMPLES = 10*RATE
NFFT, HOP = 4096, 1024
PAD = HOP//2*3
FRAMES = -(-SAMPLES//HOP)
WINDOW = np.hanning(NFFT+1)[:-1].astype('float64')
TOLERANCE = 1e-3


def spectrum(x):
    """Matches HDemucs._spec followed by _magnitude."""
    x = np.pad(x, ((0, 0), (PAD, PAD+FRAMES*HOP-x.shape[1])), mode='reflect')
    x = np.pad(x, ((0, 0), (NFFT//2, NFFT//2)), mode='reflect')
    frames = np.lib.stride_tricks.sliding_window_view(x, NFFT, axis=1)[:, ::HOP]
    z = np.fft.rfft(frames*WINDOW, axis=2)/NFFT**.5
    z = z[:, 2:2+FRAMES, :-1].transpose(0, 2, 1)
    return np.stack([z.real, z.imag], 1).reshape(1, 4, NFFT//2, FRAMES).astype('float32')


def waveform(m):
    """Matches _mask followed by _ispec for (stems, 4, bins, frames)."""
    z = m.reshape(4, 2, 2, NFFT//2, FRAMES)
    z = (z[:, :, 0]+1j*z[:, :, 1]).astype('complex128')
    z = np.pad(z, ((0, 0), (0, 0), (0, 1), (2, 2)))
    blocks = np.fft.irfft(z.transpose(0, 1, 3, 2), n=NFFT, axis=3)*NFFT**.5*WINDOW
    total = (blocks.shape[2]-1)*HOP+NFFT
    out, weight = np.zeros((4, 2, total)), np.zeros(total)
    for i in range(blocks.shape[2]):
        out[..., i*HOP:i*HOP+NFFT] += blocks[:, :, i]
        weight[i*HOP:i*HOP+NFFT] += WINDOW**2
    start = NFFT//2+PAD
    return (out[..., start:start+SAMPLES]/np.maximum(weight[start:start+SAMPLES], 1e-11)).astype('float32')


def estimate(session, block):
    frequency, time = session.run(None, {'mix': block[None].astype('float32'), 'spectrum': spectrum(block)})
    result = waveform(frequency[0])+time[0]
    if not np.isfinite(result).all():
        raise ValueError('GPU returned invalid audio')
    return result


def separate(run, samples):
    """Same normalization, context and crossfades as the CPU worker, on fixed ten-second blocks."""
    signal = samples.T
    mono = signal.mean(0)
    scale = max(float(mono.std(ddof=1)), 1e-5) if len(mono) > 1 else 1e-5
    center = float(mono.mean())
    pad, step, overlap = 2*RATE, 6*RATE, RATE//2
    padded = np.pad((signal-center)/scale, ((0, 0), (pad, pad+step)))
    result = np.empty((4, 2, len(samples)), dtype='float32')
    fade = np.linspace(0, 1, overlap, dtype='float32')
    for start in range(0, len(samples), step-overlap):
        count = min(step, len(samples)-start)
        chunk = run(padded[:, start:start+SAMPLES])[:, :, pad:pad+count]*scale+center/4
        if start:
            n = min(overlap, count)
            chunk[..., :n] = result[..., start:start+n]*(1-fade[:n])+chunk[..., :n]*fade[:n]
        result[..., start:start+count] = chunk
        if start+count == len(samples):
            break
    return result.transpose(0, 2, 1)


def main(request):
    folder = Path(request['checkpoint']).parent
    manifest = json.loads((folder/'hdemucs_high_gpu.json').read_text())
    model, reference = folder/'hdemucs_high_gpu.onnx', folder/'hdemucs_high_gpu.npz'
    for path, key in ((model, 'model'), (reference, 'reference')):
        with path.open('rb') as file:
            if hashlib.file_digest(file, 'sha256').hexdigest() != manifest[key]:
                raise ValueError('GPU separation model changed')
    if manifest['checkpoint'] != request['sha256']:
        raise ValueError('GPU separation model came from another checkpoint')
    ort.set_default_logger_severity(3)
    options = ort.SessionOptions()
    options.enable_mem_pattern = False
    session = ort.InferenceSession(str(model), options, providers=['DmlExecutionProvider', 'CPUExecutionProvider'])
    if session.get_providers()[0] != 'DmlExecutionProvider':
        raise ValueError('DirectML is unavailable')
    known = np.load(reference)
    actual = estimate(session, known['probe'])[:, :, 4*RATE:5*RATE]
    error = float(np.sqrt(((actual-known['expected'])**2).mean()/(known['expected']**2).mean()))
    if not error < TOLERANCE:
        raise ValueError(f'This GPU does not reproduce the reference stems (error {error:.2g})')
    for item in request['clips']:
        data, rate = sf.read(item['path'], start=item['start'], frames=item['frames'], dtype='float32', always_2d=True)
        if rate != RATE or data.shape != (item['frames'], 2) or not np.isfinite(data).all():
            raise ValueError('Expected complete stereo overlap at 44100 Hz')
        np.save(item['output'], separate(lambda block: estimate(session, block), data), allow_pickle=False)
    Path(request['versions']).write_text(json.dumps({'device': 'DirectML', 'gpu_model': manifest['version'],
        'gpu_model_sha256': manifest['model'], 'reference_error': error,
        'onnxruntime-directml': version('onnxruntime-directml')}))


if __name__ == '__main__':
    main(json.loads(Path(sys.argv[1]).read_text()))
