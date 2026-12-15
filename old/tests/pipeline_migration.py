"""Archived from tests/test_pipeline_migration.py for profile modernization."""
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_profiles_follow_default_order_and_comments():
    def shared_comments(text):
        return {line.split(":", 1)[0]: line.split("#", 1)[1].strip() if "#" in line else ""
                for line in text.splitlines() if line and not line[0].isspace()
                and not line.startswith("#") and ":" in line}
    default = (ROOT / "parameters/default_parameters_default.yaml").read_text()
    order = list(yaml.safe_load(default))
    comments = shared_comments(default)
    for path in (ROOT / "parameters").glob("*.yaml"):
        text = path.read_text()
        keys = [key for key in yaml.safe_load(text) if key in order]
        assert keys == sorted(keys, key=order.index), path.name
        for key, comment in shared_comments(text).items():
            if path.name == "default_parameters_fast.yaml" and key in {"pca_index_range", "shack_hartmann_autofocus"}:
                continue
            if key in comments:
                assert comment == comments[key], (path.name, key)
