import zlib

import numpy as np
import pytest

from metanno.volume import serve_volumes

AFFINE = [[0.5, 0, 0, -10], [0, 0.5, 0, -20], [0, 0, 3, 5], [0, 0, 0, 1]]


def received(payload):
    # Slices as the browser rebuilds them, the 1st bytes of every value coming first in the zlib buffer
    dtype = np.dtype(payload.data["dtype"])
    shuffled = np.frombuffer(zlib.decompress(payload.buffers[0]), dtype=np.uint8)
    return shuffled.reshape(dtype.itemsize, -1).T.copy().view(dtype).reshape(payload.data["shape"])


@pytest.mark.parametrize(
    "voxels, frame, expected_dtype",
    [
        (np.arange(2 * 3 * 4, dtype=np.int16).reshape(2, 3, 4), 0, "int16"),
        (np.arange(5 * 2 * 3 * 4, dtype=np.float64).reshape(5, 2, 3, 4), 3, "float32"),
        (np.ones((2, 3, 4), dtype=bool), 0, "float32"),
    ],
)
def test_serve_volumes_sends_metadata_and_frames(voxels, frame, expected_dtype):
    describe, load_slices = serve_volumes(lambda volume_id: {"voxels": voxels, "affine": AFFINE})

    meta = describe("t2")
    frame_count = voxels.shape[0] if voxels.ndim == 4 else 1
    assert meta == {
        "id": "t2",
        "shape": [2, 3, 4],
        "dtype": expected_dtype,
        "affine": AFFINE,
        "frames": [{}] * frame_count,
        "window": None,
        "axis_labels": None,
    }

    payload = load_slices("t2", frame, 1, 2)
    assert payload.data == {"shape": [1, 3, 4], "dtype": expected_dtype, "compression": "shuffle-deflate"}
    # The single zlib buffer holds the slices in C order, as the browser uploads them into the 3D texture
    expected = (voxels[frame] if voxels.ndim == 4 else voxels)[1:2]
    np.testing.assert_array_equal(received(payload), expected.astype(expected_dtype))


def test_serve_volumes_reads_slices_of_one_frame_of_a_memory_mapped_volume(tmp_path):
    voxels = np.lib.format.open_memmap(tmp_path / "dce.npy", mode="w+", dtype=np.uint16, shape=(3, 2, 3, 4))
    voxels[:] = np.arange(3, dtype=np.uint16)[:, None, None, None]
    frames = [{"label": "t0"}, {"label": "t1"}, {"label": "t2"}]
    describe, load_slices = serve_volumes(
        lambda volume_id: {"voxels": voxels, "affine": AFFINE, "frames": frames, "window": [1, 2]}
    )

    assert describe("dce")["frames"] == frames
    assert describe("dce")["window"] == [1, 2]
    assert set(received(load_slices("dce", 2, 0, 2)).ravel()) == {2}


def test_serve_volumes_keeps_one_row_and_column_every_step():
    voxels = np.arange(2 * 5 * 4, dtype=np.int16).reshape(2, 5, 4)
    describe, load_slices = serve_volumes(lambda volume_id: {"voxels": voxels, "affine": AFFINE})

    payload = load_slices("mg", 0, 0, 2, 2)
    assert payload.data["shape"] == [2, 3, 2]
    np.testing.assert_array_equal(received(payload), voxels[:, ::2, ::2])


def test_serve_volumes_keeps_one_slice_every_stride():
    voxels = np.arange(5 * 3 * 4, dtype=np.int16).reshape(5, 3, 4)
    describe, load_slices = serve_volumes(lambda volume_id: {"voxels": voxels, "affine": AFFINE})

    # A preview with one voxel every 2 along each axis
    payload = load_slices("ct", 0, 0, 5, 2, 2)
    assert payload.data["shape"] == [3, 2, 2]
    np.testing.assert_array_equal(received(payload), voxels[::2, ::2, ::2])


def load_t2(volume_id):
    return {"voxels": np.zeros((1, 1, 1)), "affine": AFFINE}


def load_adc(volume_id):
    return {"voxels": np.ones((1, 1, 1)), "affine": AFFINE}


def test_serve_volumes_keeps_one_server_function_per_loader():
    from pret.manager import get_manager

    t2_describe, t2_load_slices = serve_volumes(load_t2)
    adc_describe, adc_load_slices = serve_volumes(load_adc)
    # The browser calls server functions by id, so each loader needs its own ids
    functions = list(get_manager().functions.values())
    assert all(fn in functions for fn in (t2_describe, t2_load_slices, adc_describe, adc_load_slices))
