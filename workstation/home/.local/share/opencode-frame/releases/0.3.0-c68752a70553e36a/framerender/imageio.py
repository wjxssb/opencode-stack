"""Pictures in and out with OpenImageIO (bundled with Blender's Python, like numpy): float32 arrays, top row first."""
import os

import numpy as np
import OpenImageIO as oiio


def read(path, channels=None):
    inp = oiio.ImageInput.open(str(path))
    if inp is None:
        raise OSError(f'cannot read {path}: {oiio.geterror()}')
    spec = inp.spec()
    px = np.asarray(inp.read_image(0, 0, 0, spec.nchannels, oiio.FLOAT), dtype='float32').reshape(spec.height, spec.width, spec.nchannels)
    inp.close()
    return px if channels is None else px[:, :, :channels]


def read_raw16(path):
    """A 16-bit single-channel PNG as its integer values (object ids), not scaled to 0-1."""
    inp = oiio.ImageInput.open(str(path))
    if inp is None:
        raise OSError(f'cannot read {path}: {oiio.geterror()}')
    spec = inp.spec()
    px = np.asarray(inp.read_image(0, 0, 0, 1, oiio.UINT16), dtype='int32').reshape(spec.height, spec.width)
    inp.close()
    return px


def write(path, array, bits=8):
    """Write through a sibling and rename (a reader never sees half a file); PNG 8 or 16 bit, EXR float32."""
    a = np.ascontiguousarray(array, dtype='float32')
    if a.ndim == 2:
        a = a[:, :, None]
    h, w, c = a.shape
    path = str(path)
    exr = path.endswith('.exr')
    fmt = oiio.FLOAT if exr else (oiio.UINT16 if bits == 16 else oiio.UINT8)
    spec = oiio.ImageSpec(w, h, c, fmt)
    spec.attribute('DateTime', '')
    if exr:
        spec.attribute('compression', 'zip')
    tmp = os.path.join(os.path.dirname(path) or '.', f'.{os.getpid()}.{os.path.basename(path)}')
    out = oiio.ImageOutput.create(tmp)
    if out is None or not out.open(tmp, spec):
        raise OSError(f'cannot write {path}: {oiio.geterror()}')
    if exr:
        out.write_image(a)
    else:
        top = 65535 if bits == 16 else 255
        out.write_image(np.rint(np.clip(a, 0, 1) * top).astype(np.uint16 if bits == 16 else np.uint8))
    out.close()
    os.replace(tmp, path)
