"""Convert the pinned HDemucs checkpoint for DirectML. Run once in the timeline environment:

    D:/AI-DJ-data/timeline/venv/Scripts/python.exe -m scripts.setup_gpu_stems D:/AI-DJ-data
"""
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import torch
import torchaudio

SOURCES = ['drums', 'bass', 'other', 'vocals']
SAMPLES = 10*44100
CHECKPOINT = 'a004b2790d73ffeaa535db458a1a79b539dfdbafbccc31f275d07e632ebd7816'
VERSION = 'hdemucs-directml-1'


class GLU(torch.nn.Module):
    """DirectML returned wrong values for the exported GLU on an RX 5700. Same math, other operators."""
    def __init__(self, dim=1):
        super().__init__()
        self.dim = dim

    def forward(self, x):
        assert self.dim in (1, 1-x.ndim)
        half = x.shape[1]//2
        return x[:, :half]*torch.sigmoid(x[:, half:])


def swap(module):
    for name, child in module.named_children():
        if isinstance(child, torch.nn.GLU):
            setattr(module, name, GLU(child.dim))
        else:
            swap(child)


class Core(torch.nn.Module):
    """The network without its Fourier transforms, which stay on the CPU."""
    def __init__(self, model):
        super().__init__()
        self.model = model

    def forward(self, mix, spectrum):
        kept = []
        def capture(z, length=None):
            kept.append(z)
            return torch.zeros(1, 4, 2, SAMPLES)
        self.model._spec = lambda x: spectrum
        self.model._magnitude = self.model._mask = lambda x: x
        self.model._ispec = capture
        time = self.model(mix)
        return kept[0], time


def main(root):
    folder = Path(root)/'separation/models'
    checkpoint = folder/'hdemucs_high_trained.pt'
    model = torchaudio.models.hdemucs_high(sources=SOURCES)
    with checkpoint.open('rb') as file:
        if hashlib.file_digest(file, 'sha256').hexdigest() != CHECKPOINT:
            raise ValueError('HDemucs checkpoint mismatch')
        file.seek(0)
        model.load_state_dict(torch.load(file, map_location='cpu', weights_only=True), strict=True)
    model.eval()
    # Deterministic music-like probe: pulses, tones and noise in both channels.
    clock = torch.arange(SAMPLES)/44100
    generator = torch.Generator().manual_seed(5)
    probe = torch.stack([.3*torch.sin(2*np.pi*55*clock)*(clock % .5 < .2)+.2*torch.sin(2*np.pi*f*clock)
                         + .15*torch.randn(SAMPLES, generator=generator)*(clock % .5 < .05) for f in (440, 660)])[None]
    with torch.inference_mode():
        expected = model(probe)[0]
        spectrum = model._magnitude(model._spec(probe))
    swap(model)
    torch.nn.functional.glu = lambda x, dim=1: GLU(dim)(x)
    torch.eye = lambda n, **_: torch.from_numpy(np.eye(int(n), dtype=bool))
    from torch.onnx._internal import onnx_proto_utils
    onnx_proto_utils._add_onnxscript_fn = lambda proto, operators: proto  # No custom functions here.
    staged, target = folder/'hdemucs_high_gpu.tmp', folder/'hdemucs_high_gpu.onnx'
    core = Core(model).eval()
    with torch.no_grad():
        torch.onnx.export(core, (probe, spectrum.clone()), str(staged), input_names=['mix', 'spectrum'],
                          output_names=['frequency', 'time'], opset_version=17, dynamo=False)
    staged.replace(target)
    # One second per stem is enough to expose a wrong operator without a huge file.
    np.savez_compressed(folder/'hdemucs_high_gpu.npz', probe=probe[0].numpy(),
                        expected=expected[:, :, 4*44100:5*44100].numpy())
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    (folder/'hdemucs_high_gpu.json').write_text(json.dumps(dict(
        version=VERSION, checkpoint=CHECKPOINT, model=digest(target), reference=digest(folder/'hdemucs_high_gpu.npz'),
        exporter=digest(Path(__file__)), torch=torch.__version__, torchaudio=torchaudio.__version__)))
    print('Saved', target)


if __name__ == '__main__':
    main(sys.argv[1])
