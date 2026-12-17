from numbers import Integral

from .common import (
    validate_batching, validate_frequencies, validate_propagation,
    validate_registration, validate_saving, validate_shack_hartmann, validate_svd,
)


def validate(parameters):
    validate_batching(parameters)
    validate_saving(parameters)
    validate_propagation(parameters)
    validate_registration(parameters)
    validate_frequencies(parameters)
    validate_shack_hartmann(parameters)
    validate_svd(parameters)
    ranges = parameters["pca_indices"]
    if not isinstance(ranges, (list, tuple)):
        raise TypeError("pca_indices must be a sequence of integer pairs")
    for pair in ranges:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2 or
                any(isinstance(i, bool) or not isinstance(i, Integral) for i in pair)):
            raise TypeError("pca_indices must contain integer pairs")
        if not 0 <= pair[0] < pair[1] <= parameters["batch_size"]:
            raise ValueError("pca_indices must satisfy 0 <= start < end <= batch_size")
