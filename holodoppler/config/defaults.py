"""Locate bundled defaults independently of editable GUI settings."""
import sys
from pathlib import Path
from typing import Any, Mapping

from .loader import load_config


def parameters_dir() -> Path:
    """Locate presets from the checkout, installed package, or frozen application."""
    if getattr(sys, "frozen", False):
        candidates = [Path(sys.executable).resolve().parent / "parameters"]
        bundle = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        candidates.extend((bundle / "parameters", bundle / "holodoppler" / "parameters"))
    else:
        package = Path(__file__).resolve().parents[1]
        candidates = [package.parent / "parameters", package / "parameters"]
    for candidate in candidates:
        if (candidate / "defaults/default.yaml").is_file():
            return candidate
    raise FileNotFoundError("Parameter presets not found. Expected parameters/ in: "
                            + ", ".join(str(path) for path in candidates))


def load_pipeline_defaults(pipeline_name: str) -> dict:
    if not isinstance(pipeline_name, str) or not pipeline_name.isidentifier():
        raise ValueError(f"Invalid pipeline_name: {pipeline_name!r}")
    path = parameters_dir() / "defaults" / f"{pipeline_name}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"Missing canonical configuration: {path}")
    values = load_config(path)
    if values.get("pipeline_name") != pipeline_name:
        raise ValueError(f"Incorrect pipeline_name in {path}")
    return values


def merge_defaults(parameters: Mapping[str, Any]) -> dict[str, Any]:
    if "pipeline_name" not in parameters:
        raise ValueError("Missing pipeline_name")
    return load_pipeline_defaults(parameters["pipeline_name"]) | dict(parameters)
