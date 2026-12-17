from math import isfinite
from numbers import Integral, Real

from .common import validate_frames, validate_compression


FFT_MAPS = ("moment0", "moment1", "moment2", "moment0ff")
PCA_MAPS = ("pca_sum", "pca_sum_ff")


def _integer(value, name, minimum):
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _number(value, name, *, signed=False):
    if (isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value)
            or (value == 0 if signed else value <= 0)):
        raise ValueError(f"Invalid or unresolved {name}: {value!r}")
    return float(value)


def _range(bounds, size, name):
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        raise ValueError(f"{name} must contain [start, end]")
    start = _integer(bounds[0], name, 0)
    end = _integer(bounds[1], name, start + 1)
    if end > size:
        raise ValueError(f"{name} end must be <= time_window ({size})")
    return start, end


def _frequency_slices(ranges, size):
    if not isinstance(ranges, (list, tuple)) or not ranges:
        raise ValueError("frequency_ranges must contain at least one [start, end] range")
    merged = []
    for start, end in sorted(_range(pair, size, "frequency_ranges") for pair in ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    return tuple(slice(start, end) for start, end in merged)


def validate(p):
    from holodoppler.saving.default_output import validate_outputs

    validate_frames(p)
    validate_compression(p)
    size = _integer(p["time_window"], "time_window", 1)
    _integer(p["accu"], "accu", 1)
    mode = p["mode"]
    if mode not in ("fft", "pca"):
        raise ValueError("mode must be fft or pca")
    for key in ("image_registration", "shack_hartmann_autofocus"):
        if not isinstance(p[key], bool):
            raise ValueError(f"{key} must be a boolean")
    _number(p["sampling_freq"], "sampling_freq")
    _number(p["z"], "z", signed=True)
    _number(p["wavelength"], "wavelength")
    pitch = p["pixel_pitch"]
    if not isinstance(pitch, (tuple, list)) or len(pitch) != 2:
        raise ValueError("pixel_pitch must be a scalar or [y, x]")
    for value in pitch:
        _number(value, "pixel_pitch")
    validate_filter(p, size)
    if mode == "fft":
        _frequency_slices(p["frequency_ranges"], size)
    else:
        _range(p["pca_index_range"], size, "pca_index_range")
    validate_outputs(p)


def validate_filter(parameters, size):
    svd = parameters["svd_filter"]
    if isinstance(svd, bool) or not isinstance(svd, Integral) or abs(svd) >= size:
        raise ValueError("svd_filter must be an integer with abs(svd_filter) < time_window")
    if parameters["mode"] == "pca" and svd:
        raise ValueError("svd_filter is only available in FFT mode")
