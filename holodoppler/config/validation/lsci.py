from math import isfinite
from numbers import Real

from .common import integer, validate_batching, validate_ecc, validate_exports, validate_saving


def validate(p):
    validate_batching(p, size="lsci_time_window_size", stride="lsci_time_window_stride")
    validate_saving(p)
    validate_exports(p)
    validate_ecc(p)
    integer(p, "lsci_pixel_window_size")
    if p["lsci_pixel_window_size"] % 2 != 1:
        raise ValueError("lsci_pixel_window_size must be odd")
    if p["lsci_pixel_window_boundary_mode"] not in {
        "reflect", "constant", "nearest", "mirror", "wrap"}:
        raise ValueError("Unsupported lsci_pixel_window_boundary_mode")
    value = p["lsci_pixel_window_boundary_cval"]
    if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
        raise ValueError("lsci_pixel_window_boundary_cval must be finite")
