import numpy as np
import pytest
import yaml

from holodoppler.config.resolver import resolve_frequency_bounds
from holodoppler.core.doppler_images import directional, composite_band
from holodoppler.core.filtering import frequency_symmetric_filtering, symmetric_frequency_slices
from holodoppler.core.moments import neg_spectral_entropy
from scipy.ndimage import gaussian_filter


def test_yaml_bounds_after_subsampling():
    config = yaml.safe_load("""
    sampling_freq: 1600
    skip_every: 2
    high_freq: end
    frequency_bands: [[0, nyquist], [400, end]]
    moments_frequency_ranges: [[0, end]]
    color_Doppler_low_frequency_band: [0, nyquist]
    color_Doppler_high_frequency_band: [200, end]
    directional_Doppler_frequency_band: [0, end]
    compute_gaussian_width_prefilter_max_freq: nyquist
    """)
    p = resolve_frequency_bounds(config)
    end = np.nextafter(400., np.inf)
    assert p["high_freq"] == end
    assert p["frequency_bands"] == [[0, 400], [400, end]]
    assert p["moments_frequency_ranges"] == [[0, end]]
    assert p["color_Doppler_low_frequency_band"] == [0, 400]
    assert p["color_Doppler_high_frequency_band"] == [200, end]
    assert p["directional_Doppler_frequency_band"] == [0, end]
    assert p["compute_gaussian_width_prefilter_max_freq"] == 400
    assert config["frequency_bands"][0][1] == "nyquist"


@pytest.mark.parametrize("size", [7, 8])
@pytest.mark.parametrize("upper", ["nyquist", "end"])
def test_full_band_includes_dc_and_counts_nyquist_once(size, upper):
    high = resolve_frequency_bounds(dict(sampling_freq=800, high_freq=upper))["high_freq"]
    mask, _ = frequency_symmetric_filtering(np, np.fft, size, 800, 0, high)
    expected = np.ones(size, dtype=bool)
    if upper == "nyquist" and size % 2 == 0:
        expected[size // 2] = False
    np.testing.assert_array_equal(mask, expected)
    slices = symmetric_frequency_slices(size, 800, 0, high)
    np.testing.assert_array_equal(np.r_[slices], np.flatnonzero(expected))
    psd = np.full((size, 1, 1), 2.)
    pos, neg = directional(np, gaussian_filter, psd, 0, high, 800, 0)
    assert pos.item() == 2 * ((size + 1) // 2)
    assert (pos + neg).item() == 2 * expected.sum()
    np.testing.assert_allclose(neg_spectral_entropy(np, psd, 0, high, 800),
                               expected.sum() * 2 * np.log(2))


def test_color_band_excludes_upper_bin_and_does_not_round_down():
    power = np.zeros((8, 1, 1))
    power[[1, 3]] = 10
    assert composite_band(np, gaussian_filter, power, 101, 300, 800, 1).item() == 0


@pytest.mark.parametrize("fs", [30001, 37000, 39123])
def test_nyquist_roundoff(fs):
    for bound, count in (("nyquist", 13), ("end", 14)):
        high = resolve_frequency_bounds(dict(sampling_freq=fs, high_freq=bound))["high_freq"]
        mask, _ = frequency_symmetric_filtering(np, np.fft, 14, fs, 0, high)
        assert mask.sum() == count


@pytest.mark.parametrize("extension", [".holo", ".cine"])
def test_pipeline_resolves_per_recording(monkeypatch, extension):
    from types import SimpleNamespace
    from holodoppler.core import pipeline
    from holodoppler.pipelines import main_default
    from test_default_pipeline_contract import parameters

    reader = SimpleNamespace(extension=extension, total_frames=1024,
        footer={"compute_settings": {"image_rendering": {}}, "info": {"camera_fps": 1600}},
        header=SimpleNamespace(extra={"FrameRate": 1600}))
    source = "use_holovibes" if extension == ".holo" else "use_metadata"
    config = parameters(outputs={}, sampling_freq=source, skip_every=2, low_freq=0, high_freq="end",
                        frequency_bands=((0, "nyquist"),), moments_frequency_ranges=((0, "end"),))
    for module, prepare in ((main_default, main_default._prepare_input),
                            (pipeline, pipeline.prepare_input)):
        monkeypatch.setattr(module, "FileReader", lambda path: reader)
        resolved = prepare("input" + extension, config)[1]
        assert resolved["frequency_bands"] == ((0, 400),)
        assert resolved["high_freq"] == np.nextafter(400., np.inf)
        assert resolved["moments_frequency_ranges"] == ((0, resolved["high_freq"]),)
        assert config["sampling_freq"] == source
        assert config["high_freq"] == "end"
