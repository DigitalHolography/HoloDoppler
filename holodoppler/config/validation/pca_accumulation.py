from numbers import Integral


def validate(parameters):
    for key in ("batch_size", "accumulation", "batch_stride"):
        value = parameters[key]
        if isinstance(value, bool) or not isinstance(value, Integral):
            raise TypeError(f"{key} must be a positive integer")
        if value <= 0:
            raise ValueError(f"{key} must be positive")
    bounds = parameters["pca_range"]
    if (not isinstance(bounds, (list, tuple)) or len(bounds) != 2
            or any(isinstance(v, bool) or not isinstance(v, Integral) for v in bounds)):
        raise TypeError("pca_range must contain two integers")
    if not 0 <= bounds[0] < bounds[1] <= parameters["batch_size"]:
        raise ValueError("pca_range must satisfy 0 <= start < end <= batch_size")
