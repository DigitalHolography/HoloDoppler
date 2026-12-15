from numbers import Integral

from .common import (
    integer, validate_batching, validate_saving, validate_exports,
    validate_registration, validate_propagation, validate_memory_budget,
)


def validate(parameters):
    validate_batching(parameters)
    validate_saving(parameters)
    validate_exports(parameters)
    validate_propagation(parameters)
    validate_registration(parameters, reference=False)
    if parameters["image_registration"]:
        validate_memory_budget(parameters, "registration_block_size_mib")
    integer(parameters, "accumulation")
    bounds = parameters["pca_range"]
    if (not isinstance(bounds, (list, tuple)) or len(bounds) != 2
            or any(isinstance(v, bool) or not isinstance(v, Integral) for v in bounds)):
        raise TypeError("pca_range must contain two integers")
    if not 0 <= bounds[0] < bounds[1] <= parameters["batch_size"]:
        raise ValueError("pca_range must satisfy 0 <= start < end <= batch_size")
