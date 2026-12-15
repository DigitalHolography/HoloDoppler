"""Experimental twin suppression on accumulated Doppler power."""
import h5py
import numpy as np
import pytest
from scipy.ndimage import gaussian_filter

from holodoppler import backend
from holodoppler.config import validate_main_parameters
from holodoppler.core.filtering import remove_twin_image
from holodoppler.pipelines import main_default as pipeline
from test_default_pipeline_contract import cpu_backend, parameters
from test_default_preview import input_reader

KEY = "moment0_twin_removed"


def correct(image, strength=1.0):
    return remove_twin_image(np, gaussian_filter, image, iterations=10,
                             strength=strength, sigma=3)


@pytest.mark.parametrize("dtype", [np.float32, np.float64])
def test_synthetic_twin(dtype):
    y, x = np.indices((61, 80))
    focused = (0.25 + 2 * (abs(y - 20 - 8*np.sin(x/10)) < 1)
               + ((x - 42)**2 + (y - 42)**2 < 100)).astype(dtype)
    observed = focused + gaussian_filter(focused, 3)
    noisy = observed + np.random.default_rng(42).normal(0, .01, observed.shape).astype(dtype)
    result = correct(noisy)
    assert result.dtype == dtype
    assert np.all(result >= 0)
    assert np.linalg.norm(result - focused) < np.linalg.norm(noisy/2 - focused)
    np.testing.assert_array_equal(correct(noisy, 0), noisy)
    for value in (0, 4):
        np.testing.assert_allclose(correct(np.full_like(noisy, value)), value/2)


@pytest.mark.parametrize("key,value", [
    ("twin_image_iterations", 0), ("twin_image_iterations", 1.5),
    ("twin_image_strength", -1), ("twin_image_sigma", np.inf), ("twin_image_sigma", 0),
])
def test_validation(key, value):
    with pytest.raises((ValueError, TypeError), match=key):
        validate_main_parameters(parameters(twin_image_removal=True, **{key: value}))


@pytest.mark.parametrize("live", [True, False])
def test_saved_images(tmp_path, monkeypatch, live):
    reader = input_reader(tmp_path, monkeypatch)
    p = parameters(live_saving=live, numpy_num_workers=0, end_frame=16,
                   twin_image_removal=True, twin_image_sigma=3,
                   outputs={"moment0": ["h5"], KEY: ["h5"], KEY+"_time_projection": ["h5"]})
    pipeline.process(reader.file_path, p)
    with h5py.File(next(tmp_path.rglob("*_output.h5"))) as h5:
        expected = np.stack([correct(frame) for frame in h5["moment0"]])
        np.testing.assert_allclose(h5[KEY][:], expected, rtol=1e-5)
        np.testing.assert_allclose(h5[KEY+"_time_projection"][:], expected.mean(0), rtol=1e-5)


def test_preview_and_original_outputs(tmp_path, monkeypatch, cpu_backend):
    reader = input_reader(tmp_path, monkeypatch)
    frames = reader.read_frames(0, 8)
    p = parameters(twin_image_sigma=3)
    original = pipeline._process_batch(p, frames.copy())
    assert KEY not in original
    p.update(twin_image_removal=True, registration_image=KEY)
    result = pipeline._process_batch(p, frames.copy())
    for name in original:
        np.testing.assert_array_equal(result[name], original[name])
    preview = pipeline.preview(reader.file_path, p, save_outputs=False)
    np.testing.assert_allclose(preview, result[KEY], rtol=1e-5)
    p.update(outputs={"moment0": ["h5"]}, registration_image="moment0")
    assert KEY not in pipeline._process_batch(p, frames.copy())


@pytest.mark.skipif(not backend.cupy_available, reason="CuPy unavailable")
def test_gpu():
    import cupy as cp
    from cupyx.scipy.ndimage import gaussian_filter as gpu_filter
    image = np.random.default_rng(17).random((20, 33), dtype=np.float32)
    result = remove_twin_image(cp, gpu_filter, cp.asarray(image), iterations=10,
                               strength=1., sigma=3)
    np.testing.assert_allclose(result.get(), correct(image), rtol=1e-5, atol=1e-6)
