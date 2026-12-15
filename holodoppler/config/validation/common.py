from numbers import Integral


def validate_batching(parameters):
    for key in ("batch_size", "batch_stride"):
        value = parameters[key]
        if isinstance(value, bool) or not isinstance(value, Integral) or value <= 0:
            raise ValueError(f"{key} must be a positive integer, got {value!r}")


def validate_backend(parameters):
    value = parameters["backend"]
    if not isinstance(value, str) or value not in {"auto", "numpy", "cupy"}:
        raise ValueError("Parameter 'backend' must be 'auto', 'numpy', or 'cupy'.")
