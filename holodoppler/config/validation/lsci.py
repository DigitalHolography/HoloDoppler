from numbers import Integral

import numpy as np


def validate(p):
    for key in ("lsci_time_window_size", "lsci_time_window_stride", "lsci_pixel_window_size"):
        value = p[key]
        if isinstance(value, bool) or not isinstance(value, Integral) or value < 1:
            raise ValueError(f"{key} must be a positive integer")
    if p["lsci_pixel_window_size"] % 2 != 1:
        raise ValueError("lsci_pixel_window_size must be odd")
    if p["lsci_pixel_window_boundary_mode"] not in {
        "reflect", "constant", "nearest", "mirror", "wrap"}:
        raise ValueError("Unsupported lsci_pixel_window_boundary_mode")
    value = p["lsci_pixel_window_boundary_cval"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value):
        raise ValueError("lsci_pixel_window_boundary_cval must be finite")
