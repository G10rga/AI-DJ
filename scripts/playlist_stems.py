"""Isolated CPU inference for stereo 44.1 kHz playlist overlaps."""
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import soundfile as sf
import torch
import torchaudio

SOURCES = ['drums', 'bass', 'other', 'vocals']
RATE = 44100


@torch.inference_mode()
def separate(model, samples):
    signal = torch.from_numpy(samples.T.copy())
    ref = signal.mean(0)
    scale = ref.std().clamp_min(1e-5)
    center = ref.mean()
    x = (signal-center)/scale
    # Two seconds of context on each side, discarded after inference.
    pad, step = 2*RATE, 6*RATE
    padded = torch.nn.functional.pad(x, (pad, pad))
    result = torch.empty((4, 2, len(samples)))
    overlap = RATE//2
    for start in range(0, len(samples), step-overlap):
        count = min(step, len(samples)-start)
        block = padded[:, start:start+count+2*pad]
        estimates = model(block.unsqueeze(0))[0, :, :, pad:pad+count]
        chunk = estimates*scale + center/4
        if start:
            chunk[..., :overlap] = torch.lerp(result[..., start:start+overlap],
                                               chunk[..., :overlap], torch.linspace(0, 1, overlap))
        result[..., start:start+count] = chunk
        if start+count == len(samples):
            break
    return result.permute(0, 2, 1).numpy()


def main(request):
    model_path = Path(request['checkpoint'])
    torch.set_num_threads(min(6, torch.get_num_threads()))
    with model_path.open('rb') as file:
        if hashlib.file_digest(file, 'sha256').hexdigest() != request['sha256']:
            raise ValueError('HDemucs checkpoint mismatch')
        file.seek(0)
        state = torch.load(file, map_location='cpu', weights_only=True)
    model = torchaudio.models.hdemucs_high(sources=SOURCES)
    model.load_state_dict(state, strict=True)
    model.eval()
    del state
    for item in request['clips']:
        data, rate = sf.read(item['path'], start=item['start'], frames=item['frames'],
                             dtype='float32', always_2d=True)
        if rate != RATE or data.shape != (item['frames'], 2) or not np.isfinite(data).all():
            raise ValueError('Expected complete stereo overlap at 44100 Hz')
        np.save(item['output'], separate(model, data), allow_pickle=False)
    Path(request['versions']).write_text(json.dumps(dict(torch=torch.__version__,
                                                        torchaudio=torchaudio.__version__)))


if __name__ == '__main__':
    main(json.loads(Path(sys.argv[1]).read_text()))
