"""Shared configuration boundary for preview and full processing."""
from numbers import Real
from typing import Any, Mapping

from .defaults import merge_defaults
from .resolver import resolve_metadata, resolve_derived_parameters
from .validation import validate_parameters, VALIDATORS


def prepare_parameters(parameters: Mapping[str, Any], reader) -> dict[str, Any]:
    name = parameters.get("pipeline_name")
    if not isinstance(name, str) or name not in VALIDATORS:
        raise ValueError(f"Unknown pipeline_name: {name!r}")
    p = resolve_metadata(merge_defaults(parameters), reader)
    p = resolve_derived_parameters(p)
    validate_parameters(p)
    if name == "fast":
        p["pixel_pitch"] = tuple(map(float, p["pixel_pitch"]))
        p["output_frame_stride"] = p["time_window"] * p["accu"]
        p["output_fps"] = p["sampling_freq"] / p["output_frame_stride"]
    elif name == "pca_accumulation":
        p["output_frame_stride"] = p["batch_stride"]
        if isinstance(p["sampling_freq"], Real):
            p.setdefault("output_fps", p["sampling_freq"] / p["batch_stride"])
    return p
