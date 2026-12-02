"""Raw symmetric moments from stored, FFT-ordered averaged spectra."""
from types import SimpleNamespace

import numpy as np
import pytest

from scripts.h5_exploration import h5_roi_spectra as viewer


def make_entry(n=8):
    # Distinct signed-frequency powers expose FFT-order and sign errors.
    return dict(spectrum=np.arange(n * 6, dtype=np.uint16).reshape(n, 2, 3),
                freq=np.fft.fftshift(np.fft.fftfreq(n, 1 / 80)),
                fs=80, label='test')


@pytest.mark.parametrize('n', [8, 9])
def test_raw_moments_signed_hz_and_inclusive_bounds(n, monkeypatch):
    entry = make_entry(n)
    original = entry['spectrum'].copy()
    monkeypatch.setattr(viewer, 'PSD_NORMALIZATION', 'unit_area')
    maps = viewer.raw_moment_images(entry, 10, 30)
    # Independent reference pairs shifted spectra and shifted frequencies.
    frequency = entry['freq']
    mask = (abs(frequency) >= 10) & (abs(frequency) <= 30)
    shifted = np.fft.fftshift(original, axes=0).astype(np.float64)
    for order in range(3):
        expected = (shifted[mask] * frequency[mask, None, None] ** order).sum(axis=0)
        np.testing.assert_allclose(maps[f'moment{order}'], expected)
    assert (maps['moment1'] < 0).all()
    np.testing.assert_array_equal(entry['spectrum'], original)


def test_dc_excluded_nyquist_included_and_zero_pixels():
    entry = make_entry()
    entry['spectrum'][:] = 0
    entry['spectrum'][0] = 60000
    entry['spectrum'][4, 0, 0] = 1000  # -40 Hz Nyquist bin.
    maps = viewer.raw_moment_images(entry, 0, 40)
    for order in range(3):
        expected = np.zeros((2, 3))
        expected[0, 0] = 1000 * (-40) ** order
        np.testing.assert_array_equal(maps[f'moment{order}'], expected)


@pytest.mark.parametrize('lower, upper', [
    (-1, 20), (20, 10), (10, 10), (0, np.inf), (np.nan, 30), (41, 50), (0, 1),
])
def test_invalid_or_empty_ranges(lower, upper):
    with pytest.raises(ValueError):
        viewer.raw_moment_images(make_entry(), lower, upper)


def test_button_action_and_cancel(monkeypatch):
    app = viewer.App.__new__(viewer.App)
    app.root = object()
    app.entries = [make_entry()]
    result = (viewer.raw_moment_images(app.entries[0], 10, 30), 10, 30, True, 0)
    shown = []
    monkeypatch.setattr(viewer, 'FrequencyRangeDialog',
                        lambda parent, entries, raw_moments: SimpleNamespace(result=result))
    monkeypatch.setattr(viewer, 'show_raw_moment_maps', lambda *args: shown.append(args))
    app.raw_moments()
    assert shown[0][0] is app.root
    assert shown[0][1] is result[0]
    assert '10 <= |f| <= 30 Hz' in shown[0][2]
    result = None
    app.raw_moments()
    app.entries = []
    app.raw_moments()
    assert len(shown) == 1
