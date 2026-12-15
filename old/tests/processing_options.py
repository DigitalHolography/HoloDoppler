"""Archived from tests/test_processing_options.py for profile modernization."""
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_profiles_group_memory_controls_under_backend_management():
    root = Path(__file__).resolve().parents[1] / 'parameters'
    keys = ('svd_block_size_mib', 'registration_block_size_mib',
            'shack_hartmann_sub_aps_process')
    for path in root.glob('default_parameters*.yaml'):
        text = path.read_text()
        start = text.index('# backend management')
        end = text.index('# saving management')
        for key in keys:
            if key in yaml.safe_load(text):
                assert text.count(key + ':') == 1, (path.name, key)
                assert start < text.index(key + ':') < end, (path.name, key)
