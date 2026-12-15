"""Parameter checks for the default processing pipeline."""

from numbers import Integral, Real
from math import isfinite

from holodoppler.logging import logger
from holodoppler.core.filtering import (
    _welch_window, _validate_nyquist_svd,
    validate_pca_index_range,
)
from holodoppler.core.propagation import _validate_sas_parameters, _validate_zero_padding

from .common import (
    boolean, choice, integer, number, validate_batching, validate_exports,
    validate_frequencies, validate_propagation, validate_registration,
    validate_saving, validate_shack_hartmann, validate_svd, validate_memory_budget,
)


def validate_gaussian_width(p):
    if not boolean(p, "compute_gaussian_width"):
        return
    low = number(p, "compute_gaussian_width_prefilter_low_freq", minimum=0)
    if low > 0:
        integer(p, "compute_gaussian_width_prefilter_order")
        key = "compute_gaussian_width_prefilter_max_freq"
        if p[key] is not None and number(p, key) <= low:
            raise ValueError(f"{key} must exceed compute_gaussian_width_prefilter_low_freq")
    if boolean(p, "compute_gaussian_width_svd_filter"):
        choice(p, "compute_gaussian_width_svd_filter_mode", ("number_of_values", "amplitude_threshold"))
        boolean(p, "compute_gaussian_width_svd_remove_dc")
        number(p, "compute_gaussian_width_svd_threshold")


def validate_spectrogram(p):
    if not boolean(p, "save_spectograms"):
        return
    shape = p["spectrogram_resize_shape"]
    if not isinstance(shape, (tuple, list)) or len(shape) != 2 or any(
            isinstance(x, bool) or not isinstance(x, Integral) or x <= 0 for x in shape):
        raise ValueError("spectrogram_resize_shape must contain two positive integers")
    if integer(p, "spectrogram_resize_order", 0) > 5:
        raise ValueError("spectrogram_resize_order must be between 0 and 5")
    start = number(p, "spectrogram_frequency_start")
    end = number(p, "spectrogram_frequency_end")
    if not 0 <= start < end <= .5:
        raise ValueError("Require 0 <= spectrogram_frequency_start < spectrogram_frequency_end <= 0.5")
    integer(p, "spectrogram_frequency_binning")


def validate_main_parameters(parameters):
    """Check each main-pipeline parameter after metadata resolution without mutation."""

    from holodoppler.saving.default_output import validate_outputs
    from holodoppler.saving.media import validate_video_temporal_sigma

    validate_outputs(parameters)
    validate_video_temporal_sigma(parameters["video_temporal_sigma"])

    validate_batching(parameters)
    validate_saving(parameters)
    validate_exports(parameters)
    validate_propagation(parameters, scalable=True)
    validate_registration(parameters)
    validate_frequencies(parameters)
    validate_shack_hartmann(parameters)
    validate_gaussian_width(parameters)
    validate_spectrogram(parameters)
    if boolean(parameters, "twin_image_removal"):
        integer(parameters, "twin_image_iterations")
        number(parameters, "twin_image_strength", minimum=0)
        number(parameters, "twin_image_sigma", positive=True)
    boolean(parameters, "corner_compensation")
    boolean(parameters, "save_averaged_spectrogram")
    if "force_numpy" in parameters:
        logger.warning("Parameter 'force_numpy' was removed; use backend='numpy', 'cupy', or 'auto'.")
    if "temporal_transformation" in parameters:
        raise ValueError("Parameter 'temporal_transformation' was removed; spectral processing always uses FourierTransform.")
    if not isinstance(parameters["registration_image"], str):
        raise TypeError("registration_image must be a string")
    boolean(parameters, "pca_flatfield")
    if boolean(parameters, "pca_compute"):
        window = integer(parameters, "pca_time_window")
        validate_pca_index_range(parameters["pca_index_range"], window)
        if window > parameters["batch_size"]:
            raise ValueError("pca_time_window must not exceed batch_size")

    if boolean(parameters, "welch_enabled"):
        length = integer(parameters, "welch_batch_size")
        integer(parameters, "welch_stride")
        window = parameters["welch_windowing"]
        if window is not None:
            if not isinstance(window, str):
                raise TypeError("welch_windowing must be a window name or null")
            _welch_window(window, length)
        if length > parameters["batch_size"]:
            raise ValueError("welch_batch_size must not exceed batch_size")
        if parameters["image_registration"] and length > parameters["registration_ref_batch_size"]:
            raise ValueError("welch_batch_size must not exceed registration_ref_batch_size")

    zero_padding = _validate_zero_padding(parameters["zero_padding"])
    if parameters["spatial_propagation"] == "ScalableAngularSpectrum":
        if any(zero_padding):
            raise ValueError("ScalableAngularSpectrum does not support zero_padding")
        _validate_sas_parameters(parameters["z"], parameters["pixel_pitch"],
                                 parameters["wavelength"])
        if parameters["shack_hartmann"] or parameters["shack_hartmann_autofocus"]:
            raise ValueError(
                "ScalableAngularSpectrum requires shack_hartmann: false and "
                "shack_hartmann_autofocus: false; SAS wavefront estimation is unsupported"
            )
    validate_memory_budget(parameters, "svd_block_size_mib")
    if parameters["image_registration"]:
        validate_memory_budget(parameters, "registration_block_size_mib")
    if boolean(parameters, "svd_filter_by_bloc"):
        boolean(parameters, "svd_filter_by_bloc_parallel")
        validate_memory_budget(parameters, "svd_filter_by_bloc_mib_block_size")
        size = integer(parameters, "svd_filter_by_bloc_window_size")
        if integer(parameters, "svd_filter_by_bloc_window_stride") > size:
            raise ValueError("svd_filter_by_bloc_window_stride must be <= svd_filter_by_bloc_window_size")
        integer(parameters, "svd_filter_by_bloc_threshold", 0)

    # SVD diagnostics still use the decomposition when filtering is bypassed.
    boolean(parameters, "svd_filter")
    validate_svd(parameters)
    if not isinstance(parameters["svd_pc_sum_eigenvalue_weighting"], bool):
        raise TypeError("svd_pc_sum_eigenvalue_weighting must be a boolean")
    if not isinstance(parameters["svd_remove_spatial_dc"], bool):
        raise TypeError("svd_remove_spatial_dc must be a boolean")
    _validate_nyquist_svd(parameters["svd_remove_nyquist_modes"],
                          parameters["svd_nyquist_width_bins"],
                          parameters["svd_nyquist_energy_fraction"])
    value = parameters["cumsum_threshold"]
    if not isinstance(value, Real) or isinstance(value, bool):
        raise TypeError("Parameter 'cumsum_threshold' must be a real number in (0, 1].")
    if not isfinite(value) or not 0 < value <= 1:
        raise ValueError("Parameter 'cumsum_threshold' must be finite and in (0, 1].")
    value = parameters["moments_frequency_ranges"]
    if value is not False:
        if not isinstance(value, (list, tuple)) or not all(
            isinstance(pair, (list, tuple)) and len(pair) == 2
            and all(isinstance(v, Real) and not isinstance(v, bool) for v in pair)
            for pair in value
        ):
            raise TypeError("Parameter 'moments_frequency_ranges' must be false or a sequence of real-number pairs.")
        if any(not all(isfinite(v) for v in pair) or not 0 <= pair[0] < pair[1]
               for pair in value):
            raise ValueError("Parameter 'moments_frequency_ranges' requires finite cutoffs with 0 <= low < high.")
    for key in ("color_Doppler_image", "color_Doppler_use_lab", "directional_Doppler_image"):
        if not isinstance(parameters[key], bool):
            raise TypeError(f"{key} must be a boolean")
    if parameters["color_Doppler_image"] or parameters["directional_Doppler_image"]:
        for key in (
            "color_Doppler_low_frequency_band",
            "color_Doppler_high_frequency_band",
            "directional_Doppler_frequency_band",
        ):
            enabled = parameters["color_Doppler_image" if key.startswith("color_") else "directional_Doppler_image"]
            if not enabled:
                continue
            band = parameters[key]
            if band is None and key == "directional_Doppler_frequency_band":
                continue
            if (not isinstance(band, (tuple, list)) or len(band) != 2
                    or any(isinstance(v, bool) or not isinstance(v, Real) or not isfinite(v) for v in band)
                    or not 0 <= band[0] < band[1]):
                raise ValueError(f"{key} must be [low, high] with finite frequencies and 0 <= low < high")
        if parameters["directional_Doppler_image"]:
            hues = parameters["directional_Doppler_hues"]
            if (not isinstance(hues, (tuple, list)) or len(hues) != 2
                    or any(isinstance(v, bool) or not isinstance(v, Real)
                           or not isfinite(v) or not 0 <= v <= 1 for v in hues)):
                raise ValueError("directional_Doppler_hues must contain two finite hue values in [0, 1]")
            width = parameters["directional_Doppler_gaussian_width"]
            if isinstance(width, bool) or not isinstance(width, Real) or not isfinite(width) or width < 0:
                raise ValueError("directional_Doppler_gaussian_width must be finite and nonnegative")

    logger.debug("Parameters: %s", parameters)
    return parameters
