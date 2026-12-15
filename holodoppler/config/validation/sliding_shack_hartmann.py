from .common import (
    boolean, integer, validate_memory_budget,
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
    integer(parameters, "sh_time_accumulation")
    if boolean(parameters, "svd_filtering"):
        validate_memory_budget(parameters, "svd_block_size_mib")
        validate_svd(parameters)
