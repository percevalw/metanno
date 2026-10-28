"""
Server functions that send the volumes of a user loader to `AnnotatedVolume`
"""

import zlib
from typing import Any, Callable, Dict, Tuple

from pret.manager import BinaryPayload, function_identifier, server_only

# The browser converts frames to float textures, so we send these types as is and the others as float32
SENT_DTYPES = ("uint8", "int8", "uint16", "int16", "uint32", "int32", "float32")


def serve_volumes(loader: Callable[[Any], Dict[str, Any]]) -> Tuple[Callable, Callable]:
    """
    Wrap a volume loader into the two server functions used by `AnnotatedVolume`.

    The loader reads any format and returns one volume per id:

    ```python
    {
        "voxels": voxels,  # (k, j, i) or (frame, k, j, i), anything with shape, dtype and voxels[frame]
        "affine": affine,  # 4x4, maps (i, j, k, 1) to world millimetres
        "frames": [{"label": "b50"}, {"label": "b800"}],  # optional, one per frame
        "window": [400, 800],  # optional default level and width
        "axis_labels": [["P", "A"], ["L", "R"]],  # optional, ends of the i and j axes
    }
    ```

    Each request calls the loader, so cache an expensive one, e.g. with `functools.lru_cache`. Keep the stored type
    of the voxels, eg int16, since float32 doubles the download.

    Parameters
    ----------
    loader
        Function from a volume id to the dict above, called on the server

    Returns
    -------
    describe
        `await describe(volume_id)` gives the volume metadata expected in the `volumes` prop of `AnnotatedVolume`
    load_slices
        `await load_slices(volume_id, frame, start, stop, step=1, stride=1)` gives the slices `start:stop:stride` of a
        frame, keeping one row and column every `step`, as compressed bytes for the `load_slices` prop
    """
    import numpy as np

    def describe(volume_id):
        volume = loader(volume_id)
        voxels = volume["voxels"]
        dtype = np.dtype(voxels.dtype)
        frame_count = voxels.shape[0] if len(voxels.shape) == 4 else 1
        return {
            "id": volume_id,
            "shape": [int(size) for size in voxels.shape[-3:]],
            "dtype": dtype.name if dtype.name in SENT_DTYPES else "float32",
            "affine": np.asarray(volume["affine"], dtype=float).tolist(),
            "frames": volume.get("frames") or [{} for _ in range(frame_count)],
            "window": volume.get("window"),
            "axis_labels": volume.get("axis_labels"),
        }

    def load_slices(volume_id, frame, start, stop, step=1, stride=1):
        voxels = loader(volume_id)["voxels"]
        data = np.asarray(voxels[frame, start:stop:stride] if len(voxels.shape) == 4 else voxels[start:stop:stride])
        data = data[:, ::step, ::step]
        if data.dtype.name not in SENT_DTYPES:
            data = data.astype(np.float32)
        data = np.ascontiguousarray(data)
        # Links can be slow (about 0.5 MB/s from home) so we zlib every request, after grouping the 1st bytes of
        # all values, then the 2nd ones, which saves about 15% more since neighbouring high bytes repeat
        shuffled = np.ascontiguousarray(data.view(np.uint8).reshape(-1, data.itemsize).T)
        meta = {"shape": list(data.shape), "dtype": data.dtype.name, "compression": "shuffle-deflate"}
        return BinaryPayload(meta, [zlib.compress(shuffled, 1)])

    # Server function ids derived from the loader, so that two loaders do not share them
    prefix = f"metanno.volume:{function_identifier(loader)}"
    return server_only(describe, f"{prefix}:describe"), server_only(load_slices, f"{prefix}:load_slices")
