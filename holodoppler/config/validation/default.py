"""Parameter checks for the default processing pipeline."""

from numbers import Integral, Real
from math import isfinite

from holodoppler.logging import logger
from holodoppler.core.filtering import (
    _welch_window, _validate_adaptive_svd, _validate_nyquist_svd,
    validate_pca_index_range,
)
from holodoppler.core.shack_hartmann import _validate_pca_index_range
from holodoppler.core.propagation import _validate_sas_parameters, _validate_zero_padding


def validate_main_parameters(parameters):
    """Check each main-pipeline parameter after metadata resolution without mutation."""

    from holodoppler.saving.default_output import validate_outputs
    validate_outputs(parameters)
    from holodoppler.saving.media import validate_video_temporal_sigma
    validate_video_temporal_sigma(parameters["video_temporal_sigma"])

    value = parameters["skip_every"]
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, Integral):
            raise TypeError("skip_every must be an integer or None")
        if value <= 0:
            raise ValueError("skip_every must be positive")

    value = parameters["pipeline_name"]
    if not (isinstance(value, str)):
        raise TypeError(
            f"Parameter 'pipeline_name' must be a string; got {value!r} ({type(value).__name__})."
        )

    value = parameters["live_saving"]
    if not isinstance(value, bool):
        raise TypeError("Parameter 'live_saving' must be a boolean.")

    value = parameters["h5compression"]
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, Integral):
            raise TypeError("Parameter 'h5compression' must be an integer from 0 to 9 or null.")
        if not 0 <= value <= 9:
            raise ValueError("Parameter 'h5compression' must be between 0 and 9.")

    value = parameters["num_saving_workers"]
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError("Parameter 'num_saving_workers' must be an integer.")
    if value < 0:
        raise ValueError("Parameter 'num_saving_workers' must be nonnegative.")

    value = parameters["saving_queue_depth"]
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, Integral):
            raise TypeError("Parameter 'saving_queue_depth' must be an integer or null.")
        if value < 1:
            raise ValueError("Parameter 'saving_queue_depth' must be positive.")

    if "force_numpy" in parameters:
        logger.warning("Parameter 'force_numpy' was removed; use backend='numpy', 'cupy', or 'auto'.")
    if "temporal_transformation" in parameters:
        raise ValueError("Parameter 'temporal_transformation' was removed; spectral processing always uses FourierTransform.")
    value = parameters["numpy_num_workers"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'numpy_num_workers' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["cupy_async"]
    if not isinstance(value, bool):
        raise TypeError("Parameter 'cupy_async' must be a boolean.")

    value = parameters["cupy_prefetch_depth"]
    if not isinstance(value, Integral) or isinstance(value, bool):
        raise TypeError("Parameter 'cupy_prefetch_depth' must be an integer.")
    if value < 1:
        raise ValueError("Parameter 'cupy_prefetch_depth' must be at least one.")

    value = parameters["batch_size"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'batch_size' must be an integer; got {value!r} ({type(value).__name__})."
        )

    if not isinstance(parameters["registration_image"], str):
        raise TypeError("registration_image must be a string")
    if not isinstance(parameters["pca_flatfield"], bool):
        raise TypeError("pca_flatfield must be a boolean")
    if not isinstance(parameters["pca_compute"], bool):
        raise TypeError("pca_compute must be a boolean")
    window = parameters["pca_time_window"]
    if isinstance(window, bool) or not isinstance(window, Integral):
        raise TypeError("pca_time_window must be a positive integer")
    if window <= 0:
        raise ValueError("pca_time_window must be positive")
    bounds = parameters["pca_index_range"]
    validate_pca_index_range(bounds, window)
    if parameters["pca_compute"] and window > parameters["batch_size"]:
        raise ValueError("pca_time_window must not exceed batch_size")

    if not isinstance(parameters["welch_enabled"], bool):
        raise TypeError("welch_enabled must be a boolean")
    for key in ("welch_batch_size", "welch_stride"):
        value = parameters[key]
        if isinstance(value, bool) or not isinstance(value, Integral):
            raise TypeError(f"{key} must be a positive integer")
        if value <= 0:
            raise ValueError(f"{key} must be positive")
    window = parameters["welch_windowing"]
    if window is not None:
        if not isinstance(window, str):
            raise TypeError("welch_windowing must be a window name or null")
        _welch_window(window, parameters["welch_batch_size"])
    if parameters["welch_enabled"]:
        length = parameters["welch_batch_size"]
        if length > parameters["batch_size"]:
            raise ValueError("welch_batch_size must not exceed batch_size")
        if (parameters["image_registration"]
                and length > parameters["registration_ref_batch_size"]):
            raise ValueError("welch_batch_size must not exceed registration_ref_batch_size")

    value = parameters["first_frame"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'first_frame' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["batch_stride"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'batch_stride' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["end_frame"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'end_frame' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["spatial_propagation"]
    if isinstance(value, str) and value in ("use_holovibes", "use_metadata"):
        raise ValueError(
            f"Parameter 'spatial_propagation' has unresolved metadata placeholder {value!r}; "
            "required: spatial transformation name. Supply it explicitly or check the file metadata."
        )
    if not (isinstance(value, str)):
        raise TypeError(
            f"Parameter 'spatial_propagation' must be a string; got {value!r} ({type(value).__name__})."
        )

    value = parameters["z"]
    if isinstance(value, str) and value in ("use_holovibes", "use_metadata"):
        raise ValueError(
            f"Parameter 'z' has unresolved metadata placeholder {value!r}; "
            "required: numeric propagation distance in meters. Supply it explicitly or check the file metadata."
        )
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'z' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["wavelength"]
    if isinstance(value, str) and value in ("use_holovibes", "use_metadata"):
        raise ValueError(
            f"Parameter 'wavelength' has unresolved metadata placeholder {value!r}; "
            "required: numeric wavelength in meters. Supply it explicitly or check the file metadata."
        )
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'wavelength' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["pixel_pitch"]
    if isinstance(value, str) and value in ("use_holovibes", "use_metadata"):
        raise ValueError(
            f"Parameter 'pixel_pitch' has unresolved metadata placeholder {value!r}; "
            "required: numeric pixel pitches [y, x] in meters. Supply it explicitly or check the file metadata."
        )
    if not (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(isinstance(v, Real) and not isinstance(v, bool) for v in value)
    ):
        raise TypeError(
            f"Parameter 'pixel_pitch' must be a pair of real numbers [y, x]; got {value!r} ({type(value).__name__})."
        )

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

    value = parameters["Fresnel_use_ouput_kernel"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'Fresnel_use_ouput_kernel' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["filter2d"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'filter2d' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["filter2d_low"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'filter2d_low' must be a real number; got {value!r} ({type(value).__name__})."
        )

    for key in ("svd_block_size_mib", "registration_block_size_mib", "svd_filter_by_bloc_mib_block_size"):
        value = parameters[key]
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, Real):
            raise TypeError(f"{key} must be a real number or null")
        if not isfinite(value) or value <= 0:
            raise ValueError(f"{key} must be finite and positive")

    if not isinstance(parameters["svd_filter_by_bloc_parallel"], bool):
        raise TypeError("svd_filter_by_bloc_parallel must be a boolean")
    if not isinstance(parameters["svd_filter_by_bloc"], bool):
        raise TypeError("svd_filter_by_bloc must be a boolean")
    for key, minimum in (("svd_filter_by_bloc_window_size", 1),
                                   ("svd_filter_by_bloc_window_stride", 1),
                                   ("svd_filter_by_bloc_threshold", 0)):
        value = parameters[key]
        if isinstance(value, bool) or not isinstance(value, Integral):
            raise TypeError(f"{key} must be an integer")
        if value < minimum:
            raise ValueError(f"{key} must be >= {minimum}")

    if parameters["svd_filter_by_bloc_window_stride"] > parameters["svd_filter_by_bloc_window_size"]:
        raise ValueError("svd_filter_by_bloc_window_stride must be <= svd_filter_by_bloc_window_size")

    if not isinstance(parameters["svd_filter"], bool):
        raise TypeError("svd_filter must be a boolean")

    value = parameters["svd_threshold"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'svd_threshold' must be a real number; got {value!r} ({type(value).__name__})."
        )

    if not isinstance(parameters["svd_inverse_selection"], bool):
        raise TypeError("svd_inverse_selection must be a boolean")

    value = parameters["svd_filter_mode"]
    if not (isinstance(value, str)):
        raise TypeError(
            f"Parameter 'svd_filter_mode' must be a string; got {value!r} ({type(value).__name__})."
        )

    value = parameters["svd_remove_dc"]
    if parameters["svd_filter_mode"] not in {
            "number_of_values", "amplitude_threshold", "effective_rank", "participation_ratio", "energy_fraction"}:
        raise ValueError("Unknown svd_filter_mode")
    _validate_adaptive_svd(parameters["svd_effective_rank_multiplier"],
                           parameters["svd_energy_fraction"],
                           parameters["svd_participation_ratio_multiplier"])
    if not isinstance(parameters["svd_pc_sum_eigenvalue_weighting"], bool):
        raise TypeError("svd_pc_sum_eigenvalue_weighting must be a boolean")
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'svd_remove_dc' must be a boolean; got {value!r} ({type(value).__name__})."
        )
    if not isinstance(parameters["svd_remove_spatial_dc"], bool):
        raise TypeError("svd_remove_spatial_dc must be a boolean")
    _validate_nyquist_svd(parameters["svd_remove_nyquist_modes"],
                          parameters["svd_nyquist_width_bins"],
                          parameters["svd_nyquist_energy_fraction"])

    value = parameters["sampling_freq"]
    if isinstance(value, str) and value in ("use_holovibes", "use_metadata"):
        raise ValueError(
            f"Parameter 'sampling_freq' has unresolved metadata placeholder {value!r}; "
            "required: numeric camera sampling frequency in Hz. Supply it explicitly or check the file metadata."
        )
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'sampling_freq' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["low_freq"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'low_freq' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["high_freq"]
    if isinstance(value, str) and value in ("use_holovibes", "use_metadata"):
        raise ValueError(
            f"Parameter 'high_freq' has unresolved metadata placeholder {value!r}; "
            "required: numeric upper frequency cutoff in Hz. Supply it explicitly or check the file metadata."
        )
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'high_freq' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["frequency_bands"]
    if not (
        isinstance(value, (list, tuple))
        and all(
            isinstance(pair, (list, tuple)) and len(pair) == 2
            and all(isinstance(v, Real) and not isinstance(v, bool) for v in pair)
            for pair in value
        )
    ):
        raise TypeError(
            f"Parameter 'frequency_bands' must be a sequence of real-number pairs; got {value!r} ({type(value).__name__})."
        )

    value = parameters["cumsum_threshold"]
    if not isinstance(value, Real) or isinstance(value, bool):
        raise TypeError("Parameter 'cumsum_threshold' must be a real number in (0, 1].")
    if not isfinite(value) or not 0 < value <= 1:
        raise ValueError("Parameter 'cumsum_threshold' must be finite and in (0, 1].")

    value = parameters["resize_averaged_images"]
    if not isinstance(value, bool):
        raise TypeError("Parameter 'resize_averaged_images' must be a boolean.")

    if not isinstance(parameters["compute_gaussian_width"], bool):
        raise TypeError("compute_gaussian_width must be a boolean")
    if not isinstance(parameters["compute_gaussian_width_prefilter_low_freq"], Real):
        raise TypeError("compute_gaussian_width_prefilter_low_freq must be a Real")
    if not isinstance(parameters["compute_gaussian_width_prefilter_order"], int):
        raise TypeError("compute_gaussian_width_prefilter_order must be an int")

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

    value = parameters["registration_flatfield_gw"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'registration_flatfield_gw' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["image_registration"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'image_registration' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["registration_ref_first_frame"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'registration_ref_first_frame' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["registration_ref_batch_size"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'registration_ref_batch_size' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["registration_radius"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'registration_radius' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["registration_sub_pixel"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'registration_sub_pixel' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["image_registration_with_ecc"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'image_registration_with_ecc' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["registration_ecc_radius"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'registration_ecc_radius' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["registration_ecc_min_threshold"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'registration_ecc_min_threshold' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["corner_compensation"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'corner_compensation' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["square"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'square' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["overwrite_option"]
    if not (isinstance(value, str)):
        raise TypeError(
            f"Parameter 'overwrite_option' must be a string; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_autofocus"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_autofocus' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_autofocus_z4_threshold_rad"]
    if value is not None :
        if isinstance(value, bool) or not isinstance(value, Real):
            raise TypeError("shack_hartmann_autofocus_z4_threshold_rad must be a real number")
        if not isfinite(value) or value <= 0:
            raise ValueError("shack_hartmann_autofocus_z4_threshold_rad must be finite and positive")

    value = parameters["shack_hartmann_autofocus_batch_size"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_autofocus_batch_size' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_image"]
    if not isinstance(value, str):
        raise TypeError("shack_hartmann_image must be a string")
    if value not in ("moment0", "pca_sum"):
        raise ValueError("shack_hartmann_image must be 'moment0' or 'pca_sum'")
    _validate_pca_index_range(parameters["shack_hartmann_pca_index_range"])

    value = parameters["shack_hartmann_sub_aps_process"]
    if not isinstance(value, str):
        raise TypeError("shack_hartmann_sub_aps_process must be a string")
    if value not in ("sequential", "parallel"):
        raise ValueError("shack_hartmann_sub_aps_process must be 'sequential' or 'parallel'")

    value = parameters["shack_hartmann_svd_regularization"]
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError("shack_hartmann_svd_regularization must be a real number")
    if not isfinite(value) or value < 0:
        raise ValueError("shack_hartmann_svd_regularization must be finite and nonnegative")

    value = parameters["shack_hartmann_nx_subap"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_nx_subap' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_ny_subap"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_ny_subap' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_svd_threshold"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_svd_threshold' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_pupil_threshold"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_pupil_threshold' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_deviation_threshold"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_deviation_threshold' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_shifts_pixel_range_threshold"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_shifts_pixel_range_threshold' must be a real number; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_graph_laplacian"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_graph_laplacian' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_zernike_fit"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'shack_hartmann_zernike_fit' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["shack_hartmann_zernike_fit_modes"]
    if not (
        isinstance(value, (list, tuple))
        and all(isinstance(v, Integral) and not isinstance(v, bool) for v in value)
    ):
        raise TypeError(
            f"Parameter 'shack_hartmann_zernike_fit_modes' must be a sequence of integers; got {value!r} ({type(value).__name__})."
        )

    value = parameters["save_spectograms"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'save_spectograms' must be a boolean; got {value!r} ({type(value).__name__})."
        )

    value = parameters["spectrogram_resize_shape"]
    if not (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(isinstance(v, Integral) and not isinstance(v, bool) for v in value)
    ):
        raise TypeError(
            f"Parameter 'spectrogram_resize_shape' must be a pair of integers; got {value!r} ({type(value).__name__})."
        )

    value = parameters["spectrogram_resize_order"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'spectrogram_resize_order' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["spectrogram_frequency_start"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'spectrogram_frequency_start' must be a real number; got {value!r} ({type(value).__name__})."
        )
    if not 0 <= value <= 0.5:
        raise ValueError(
            f"Parameter 'spectrogram_frequency_start' must be between 0 and 0.5; got {value!r}."
        )

    value = parameters["spectrogram_frequency_end"]
    if not (isinstance(value, Real) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'spectrogram_frequency_end' must be a real number; got {value!r} ({type(value).__name__})."
        )
    if not 0 <= value <= 0.5:
        raise ValueError(
            f"Parameter 'spectrogram_frequency_end' must be between 0 and 0.5; got {value!r}."
        )

    value = parameters["spectrogram_frequency_binning"]
    if not (isinstance(value, Integral) and not isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'spectrogram_frequency_binning' must be an integer; got {value!r} ({type(value).__name__})."
        )

    value = parameters["save_averaged_spectrogram"]
    if not (isinstance(value, bool)):
        raise TypeError(
            f"Parameter 'save_averaged_spectrogram' must be a boolean; got {value!r} ({type(value).__name__})."
        )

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
