"""Archived from tests/test_moments_frequency_ranges.py for profile modernization."""
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_yaml_defaults():
    normal = yaml.safe_load((ROOT / "parameters/default_parameters_default.yaml").read_text())
    offline = yaml.safe_load((ROOT / "parameters/default_parameters_default_offline.yaml").read_text())
    assert normal["resize_averaged_images"] is False
    assert "moments_frequency_ranges" not in normal
    assert normal["outputs"]["moment*_time_projection"] == ["png"]
    assert "frequency_bands" in normal and "frequency_bands" not in offline
    assert offline["resize_averaged_images"] is True
    assert offline["moments_frequency_ranges"] == [
        [1000, 2000], [2000, 3000], [3000, 6000], [6000, 18300], [18300, 39000], [30000, 39000]]
