"""Public configuration preparation and private processing contracts."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from holodoppler.config.defaults import merge_defaults, parameters_dir
from holodoppler.config.loader import load_config
from holodoppler.config.prepare import prepare_parameters
from holodoppler.config.validation import VALIDATORS
from holodoppler.pipelines import pipelines


def test_canonical_files_match_pipelines():
    names = {path.stem for path in (parameters_dir() / "defaults").glob("*.yaml")}
    assert names == set(VALIDATORS) == {key for key in pipelines if not key.startswith("preview_")}


@pytest.mark.parametrize("name", VALIDATORS)
def test_complete_parameters(name):
    overrides = dict(pipeline_name=name, spatial_propagation="Fresnel", high_freq=18000,
                     wavelength=852e-9, z=.1, sampling_freq=40000, pixel_pitch=(1e-6, 1e-6))
    p = prepare_parameters(overrides, SimpleNamespace(extension=".raw"))
    assert p["pipeline_name"] == name
    module = "sliding_shack_hart" if name == "sliding_shack_hartmann" else name
    source = Path(__file__).parents[1] / "holodoppler" / "pipelines" / f"main_{module}.py"
    for node in ast.walk(ast.parse(source.read_text())):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in {
            "p.get", "parameters.get", "p.setdefault", "parameters.setdefault"
        }:
            pytest.fail(f"{source.name}:{node.lineno} should use resolved parameters")
        if (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load)
                and isinstance(node.slice, ast.Constant)
                and ast.unparse(node.value) in {"parameters", "p"}):
            assert node.slice.value in p, (source.name, node.lineno, node.slice.value)


@pytest.mark.parametrize("preset", ["default_fast", "default_offline"])
def test_presets_inherit_default(preset):
    raw = load_config(parameters_dir() / "presets" / f"{preset}.yaml")
    assert raw["pipeline_name"] == "default"
    assert merge_defaults(raw)["moments_frequency_ranges"] == raw.get("moments_frequency_ranges", False)


def test_merge_preserves_overrides_and_isolates_runs():
    raw = dict(pipeline_name="default", image_registration=False, svd_threshold=0,
               saving_queue_depth=None, frequency_bands=[], outputs={})
    resolved = merge_defaults(raw)
    assert {key: resolved[key] for key in raw} == raw
    first = merge_defaults({"pipeline_name": "default"})
    first["outputs"].clear()
    assert merge_defaults({"pipeline_name": "default"})["outputs"]
    assert "backend" not in raw


def test_output_rules_replace_defaults_and_derive_flags():
    raw = dict(pipeline_name="default", z=.1, sampling_freq=40000, pixel_pitch=(1e-6, 1e-6),
               outputs={"pca_sum": ["h5"]})
    p = prepare_parameters(raw, SimpleNamespace(extension=".raw"))
    assert p["outputs"] == raw["outputs"]
    assert p["pca_compute"] and not p["compute_gaussian_width"]
    assert "pca_compute" not in raw
