"""Checks applied to resolved configurations."""
from . import fast, lsci, pca_accumulation, sliding_shack_hartmann, split_apertures
from .default import validate_main_parameters as validate_default
from .common import validate_backend

VALIDATORS = {
    "default": validate_default,
    "lsci": lsci.validate,
    "pca_accumulation": pca_accumulation.validate,
    "sliding_shack_hartmann": sliding_shack_hartmann.validate,
    "split_apertures": split_apertures.validate,
    "fast": fast.validate,
}


def validate_parameters(parameters):
    validate_backend(parameters)
    VALIDATORS[parameters["pipeline_name"]](parameters)


def validate_main_parameters(parameters):
    """Compatibility entry point for callers supplying raw default parameters."""
    from ..defaults import merge_defaults
    from holodoppler.saving.default_output import computation_parameters
    p = merge_defaults({"pipeline_name": "default", **parameters})
    validate_backend(p)
    validate_default(computation_parameters(p) | dict(parameters))
