"""Configuration boundaries shared by previews and full processing."""
from types import SimpleNamespace

import pytest

from holodoppler.config import prepare_parameters
from holodoppler.config.validation import VALIDATORS


def prepare(name="default", **changes):
    raw = dict(pipeline_name=name, z=.1, wavelength=852e-9, pixel_pitch=(1e-6, 1e-6),
               spatial_propagation="Fresnel", sampling_freq=40000, high_freq=18000)
    return prepare_parameters(raw | changes, SimpleNamespace(extension=".raw"))


@pytest.mark.parametrize("name", VALIDATORS)
def test_frame_bounds(name):
    for key, value in (("first_frame", -1), ("end_frame", -2), ("first_frame", True)):
        with pytest.raises((TypeError, ValueError), match=key):
            prepare(name, **{key: value})
    for end in (-1, 0, 100):
        assert prepare(name, first_frame=0, end_frame=end)["end_frame"] == end


@pytest.mark.parametrize("name", ["default", "sliding_shack_hartmann", "split_apertures"])
@pytest.mark.parametrize("key,value", [
    ("batch_size", 0), ("batch_stride", 0), ("low_freq", 18000), ("high_freq", 1),
    ("low_freq", -1), ("sampling_freq", 0), ("frequency_bands", [[4, 4]]),
    ("frequency_bands", [[1, float("inf")]]), ("svd_filter_mode", "typo"),
    ("spatial_propagation", "typo"), ("pixel_pitch", [1, 0]), ("wavelength", -1),
    ("num_saving_workers", -1), ("saving_queue_depth", 0),
    ("registration_radius", -1), ("registration_ref_batch_size", 0),
    ("shack_hartmann_nx_subap", 0), ("shack_hartmann_svd_regularization", -1),
])
def test_shared_checks(name, key, value):
    with pytest.raises((TypeError, ValueError), match=key):
        prepare(name, image_registration=True, **{key: value})


@pytest.mark.parametrize("key,value", [
    ("compute_gaussian_width_prefilter_order", 0),
    ("compute_gaussian_width_prefilter_order", True),
    ("compute_gaussian_width_prefilter_max_freq", 200),
    ("compute_gaussian_width_svd_filter_mode", "typo"),
    ("compute_gaussian_width_svd_threshold", float("nan")),
    ("spectrogram_frequency_end", 0), ("spectrogram_frequency_start", .5),
    ("spectrogram_resize_shape", [0, 100]), ("spectrogram_resize_order", 6),
    ("spectrogram_frequency_binning", 0),
])
def test_validation_follows_selected_outputs(key, value):
    prepare(outputs={}, **{key: value})
    with pytest.raises((TypeError, ValueError), match=key):
        prepare(**{key: value})


def test_disabled_steps_and_boundaries():
    prepare(welch_enabled=False, welch_stride=0, svd_filter_by_bloc=False,
            svd_filter_by_bloc_window_stride=0, image_registration=False,
            registration_radius=-1, compute_gaussian_width_prefilter_low_freq=0,
            compute_gaussian_width_prefilter_order=0, compute_gaussian_width_svd_filter=False,
            compute_gaussian_width_svd_filter_mode="unused", spectrogram_resize_order=0,
            spectrogram_frequency_start=0, spectrogram_frequency_end=.5)
    prepare(low_freq=0, high_freq="end", compute_gaussian_width_prefilter_max_freq=None,
            compute_gaussian_width_svd_filter_mode="amplitude_threshold")


@pytest.mark.parametrize("name", ["split_apertures", "sliding_shack_hartmann"])
def test_shared_autofocus_inputs(name):
    from holodoppler.pipelines.main_default import _get_autofocus_phase_term
    assert _get_autofocus_phase_term(prepare(name), None) == (None, None)
    with pytest.raises(ValueError, match="shack_hartmann_pca_index_range"):
        prepare(name, shack_hartmann_autofocus=True, shack_hartmann_image="pca_sum",
                shack_hartmann_autofocus_batch_size=4, shack_hartmann_pca_index_range=[0, 5])


@pytest.mark.parametrize("name", [None, [], "../default", "unknown"])
def test_name_rejected_before_loading_yaml(name, monkeypatch):
    from holodoppler.config import prepare as preparation
    monkeypatch.setattr(preparation, "merge_defaults", lambda _: pytest.fail("unexpected YAML lookup"))
    with pytest.raises(ValueError, match="pipeline_name"):
        prepare(name)


@pytest.mark.parametrize("key,value", [
    ("pca_indices", [[0, 257]]), ("pca_indices", [[0, True]]),
    ("pca_indices", [[4, 4]]), ("pca_indices", None),
])
def test_split_aperture_pca_bounds(key, value):
    with pytest.raises((TypeError, ValueError), match=key):
        prepare("split_apertures", **{key: value})


def test_valid_defaults_when_features_disabled():
    prepare(outputs={}, shack_hartmann_autofocus=False, shack_hartmann_image="unused",
            image_registration=False, registration_ref_first_frame=-1,
            image_registration_with_ecc=False, registration_ecc_min_threshold=2,
            pca_time_window=0)


@pytest.mark.parametrize("name", ["default", "pca_accumulation"])
def test_registration_budget_only_applies_to_active_registration(name):
    prepare(name, image_registration=False, registration_block_size_mib=0)
    with pytest.raises(ValueError, match="registration_block_size_mib"):
        prepare(name, image_registration=True, registration_block_size_mib=0)
