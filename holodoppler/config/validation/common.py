"""Reusable checks for resolved configurations. Validators never set defaults."""
from math import isfinite
from numbers import Integral, Real

from holodoppler.core.filtering import _validate_adaptive_svd
from holodoppler.core.shack_hartmann import _validate_pca_index_range


def boolean(p, key):
    if not isinstance(p[key], bool):
        raise TypeError(f"{key} must be a boolean")
    return p[key]


def integer(p, key, minimum=1):
    value = p[key]
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError(f"{key} must be an integer, got {value!r}")
    if value < minimum:
        raise ValueError(f"{key} must be >= {minimum}, got {value!r}")
    return value


def number(p, key, *, minimum=None, positive=False):
    value = p[key]
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{key} must be a real number, got {value!r}")
    if not isfinite(value):
        raise ValueError(f"{key} must be finite, got {value!r}")
    if positive and value <= 0:
        raise ValueError(f"{key} must be positive, got {value!r}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{key} must be >= {minimum}, got {value!r}")
    return value


def choice(p, key, options):
    value = p[key]
    if not isinstance(value, str):
        raise TypeError(f"{key} must be a string")
    if value not in options:
        raise ValueError(f"{key} must be one of {options}, got {value!r}")


def validate_backend(p):
    if p["backend"] not in ("auto", "numpy", "cupy"):
        raise ValueError("backend must be auto, numpy or cupy")


def validate_frames(p):
    integer(p, "first_frame", 0)
    integer(p, "end_frame", -1)


def validate_batching(p, *, size="batch_size", stride="batch_stride"):
    validate_frames(p)
    integer(p, size)
    integer(p, stride)
    if p["skip_every"] is not None:
        integer(p, "skip_every")
    integer(p, "numpy_num_workers", 0)
    boolean(p, "cupy_async")
    integer(p, "cupy_prefetch_depth")


def validate_saving(p):
    boolean(p, "live_saving")
    integer(p, "num_saving_workers", 0)
    if p["saving_queue_depth"] is not None:
        integer(p, "saving_queue_depth")
    boolean(p, "square")


def validate_compression(p):
    if p["h5compression"] is not None and integer(p, "h5compression", 0) > 9:
        raise ValueError("h5compression must be between 0 and 9 or null")


def validate_exports(p):
    validate_compression(p)
    choice(p, "overwrite_option", ("overwrite", "erase", "archive_old"))
    boolean(p, "resize_averaged_images")


def require_metadata(p, *keys):
    for key in keys:
        value = p[key]
        if isinstance(value, str) and value in ("use_holovibes", "use_metadata"):
            raise ValueError(f"{key} has unresolved metadata placeholder {value!r}. "
                             "Supply it explicitly or check the file metadata.")


def validate_propagation(parameters, *, scalable=False):
    require_metadata(parameters, "spatial_propagation", "z", "wavelength", "pixel_pitch")
    pitch = parameters["pixel_pitch"]
    if (not isinstance(pitch, (tuple, list)) or len(pitch) != 2 or
            any(isinstance(v, bool) or not isinstance(v, Real) for v in pitch)):
        raise TypeError("pixel_pitch must be a pair of real numbers [y, x]")
    methods = ("Fresnel", "AngularSpectrum")
    if scalable:
        methods += ("ScalableAngularSpectrum",)
    choice(parameters, "spatial_propagation", methods)
    number(parameters, "z")
    number(parameters, "wavelength", positive=True)
    if not all(isfinite(x) and x > 0 for x in parameters["pixel_pitch"]):
        raise ValueError("pixel_pitch values must be finite and positive")
    boolean(parameters, "Fresnel_use_ouput_kernel")
    if boolean(parameters, "filter2d"):
        number(parameters, "filter2d_low", minimum=0)


def validate_registration(p, *, reference=True):
    number(p, "registration_flatfield_gw", minimum=0)
    if boolean(p, "image_registration"):
        if reference:
            integer(p, "registration_ref_first_frame", 0)
            integer(p, "registration_ref_batch_size")
        number(p, "registration_radius", minimum=0)
        boolean(p, "registration_sub_pixel")
    validate_ecc(p)


def validate_ecc(p):
    if boolean(p, "image_registration_with_ecc"):
        number(p, "registration_ecc_radius", minimum=0)
        threshold = number(p, "registration_ecc_min_threshold")
        if not -1 <= threshold <= 1:
            raise ValueError("registration_ecc_min_threshold must be between -1 and 1")


def validate_memory_budget(p, key):
    if p[key] is not None:
        number(p, key, positive=True)


def validate_svd(p):
    number(p, "svd_threshold")
    boolean(p, "svd_inverse_selection")
    boolean(p, "svd_remove_dc")
    choice(p, "svd_filter_mode", ("number_of_values", "amplitude_threshold",
                                  "effective_rank", "participation_ratio", "energy_fraction"))
    _validate_adaptive_svd(p["svd_effective_rank_multiplier"], p["svd_energy_fraction"],
                           p["svd_participation_ratio_multiplier"])


def validate_frequencies(parameters):
    require_metadata(parameters, "sampling_freq", "high_freq")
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

    number(parameters, "sampling_freq", positive=True)
    low = number(parameters, "low_freq", minimum=0)
    if number(parameters, "high_freq") <= low:
        raise ValueError("high_freq must be greater than low_freq")
    for low, high in parameters["frequency_bands"]:
        if not (isfinite(low) and isfinite(high) and 0 <= low < high):
            raise ValueError("frequency_bands requires finite cutoffs with 0 <= low < high")


def validate_shack_hartmann(parameters):
    autofocus = boolean(parameters, "shack_hartmann_autofocus")
    live = boolean(parameters, "shack_hartmann")
    if autofocus:
        integer(parameters, "registration_ref_first_frame", 0)
        integer(parameters, "shack_hartmann_autofocus_batch_size")
        if parameters["shack_hartmann_autofocus_z4_threshold_rad"] is not None:
            number(parameters, "shack_hartmann_autofocus_z4_threshold_rad", positive=True)
    if not (live or autofocus):
        return
    choice(parameters, "shack_hartmann_image", ("moment0", "pca_sum"))
    if parameters["shack_hartmann_image"] == "pca_sum":
        size = parameters["shack_hartmann_autofocus_batch_size"] if autofocus else parameters["batch_size"]
        _validate_pca_index_range(parameters["shack_hartmann_pca_index_range"], size)
    choice(parameters, "shack_hartmann_sub_aps_process", ("sequential", "parallel"))
    number(parameters, "shack_hartmann_svd_regularization", minimum=0)
    validate_memory_budget(parameters, "svd_block_size_mib")
    integer(parameters, "shack_hartmann_nx_subap")
    integer(parameters, "shack_hartmann_ny_subap")
    for key in ("shack_hartmann_svd_threshold", "shack_hartmann_pupil_threshold",
                "shack_hartmann_deviation_threshold", "shack_hartmann_shifts_pixel_range_threshold"):
        number(parameters, key)
    boolean(parameters, "shack_hartmann_graph_laplacian")
    if not boolean(parameters, "shack_hartmann_zernike_fit"):
        return
    value = parameters["shack_hartmann_zernike_fit_modes"]
    if not (
        isinstance(value, (list, tuple))
        and all(isinstance(v, Integral) and not isinstance(v, bool) for v in value)
    ):
        raise TypeError(
            f"Parameter 'shack_hartmann_zernike_fit_modes' must be a sequence of integers; got {value!r} ({type(value).__name__})."
        )
