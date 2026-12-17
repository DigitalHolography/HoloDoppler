"""Numerical and export checks for time-dependent spectrogram estimators."""
import json
from pathlib import Path

import h5py
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image
import pytest

from scripts.h5_exploration import h5_estimate_velocity_proxy as estimator


@pytest.fixture
def recording(tmp_path):
    path = tmp_path / 'spectra.h5'
    parameters = dict(sampling_freq=800, batch_size=8, batch_stride=80,
                      spectrogram_frequency_binning=1)
    power = np.ones((3, 8, 4, 6))
    power[:, 1, 1:3, 2:4] = np.arange(2, 5)[:, None, None]
    power[:, 7, 1:3, 2:4] = np.arange(2, 5)[:, None, None]
    with h5py.File(path, 'w') as handle:
        handle['HD_parameters'] = json.dumps(parameters)
        handle['spectrograms'] = power
    mask = tmp_path / 'mask.png'
    pixels = np.zeros((8, 12), dtype=np.uint8)
    pixels[2:6, 4:8] = 255
    Image.fromarray(pixels).save(mask)
    return path, mask, power, parameters


def compute(recording, bands=((50, 150),), radius=3):
    path, mask, _, _ = recording
    return estimator.compute_results(path, [mask], ['artery'], ['darkred'], bands, radius, False)


def test_time_dependent_moments_and_pixelwise_correction(recording):
    result = compute(recording)
    _, _, power, _ = recording
    mask = result['masks'][0]
    assert mask.shape == (4, 6)
    assert mask.sum() == 4
    for t in range(3):
        m0 = power[t, [1, 7]].sum(axis=0)
        sigma = np.sqrt(m0 * 10000 / m0.mean())
        background = estimator.inpaint_estimator(sigma, mask, 3)
        velocity = np.sign(sigma - background) * np.sqrt(abs(sigma ** 2 - background ** 2))
        assert result['traces']['moment_0'][0, 0, t] == pytest.approx(m0[mask].mean())
        assert result['traces']['sigma_proxy'][0, 0, t] == pytest.approx(sigma[mask].mean())
        assert result['traces']['velocity_proxy'][0, 0, t] == pytest.approx(velocity[mask].mean())
    np.testing.assert_allclose(result['time'], [0, .1, .2])
    np.testing.assert_allclose(result['mean_maps']['moment_0'][0], power[:, [1, 7]].sum(axis=1).mean(axis=0))


def test_frequency_layout_cropping_binning_welch_and_skip():
    parameters = dict(sampling_freq=1600, skip_every=2, batch_size=32,
                      welch_enabled=True, welch_batch_size=16,
                      spectrogram_frequency_start=.125, spectrogram_frequency_end=.375,
                      spectrogram_frequency_binning=2)
    centers, selected, fs, resolution = estimator.frequency_axis(parameters, 6, [(60, 140)])
    np.testing.assert_allclose(centers, [25, 125, 225, 275, 175, 75])
    np.testing.assert_array_equal(np.flatnonzero(selected[0]), [1, 5])
    assert fs == 800
    assert resolution == 100
    with pytest.raises(ValueError, match='coverage'):
        estimator.frequency_axis(parameters, 6, [(250, 400)])
    with pytest.raises(ValueError, match='NF'):
        estimator.frequency_axis(parameters, 7, [(60, 140)])
    with pytest.raises(ValueError, match='no saved'):
        estimator.frequency_axis(parameters, 6, [(30, 40)])


def test_half_open_boundaries_and_arbitrary_band(recording):
    result = compute(recording, [(100, 301)])
    np.testing.assert_array_equal(np.flatnonzero(result['selections'][0]), [1, 2, 3, 5, 6, 7])
    m0 = recording[2][:, [1, 2, 3, 5, 6, 7]].sum(axis=1)
    expected = np.sqrt((260000 + 10000 * (m0[:, 1, 2] - 4)) / m0.mean(axis=(1, 2)))
    np.testing.assert_allclose(result["traces"]["moment_0"][0, 0], m0[:, 1, 2])
    np.testing.assert_allclose(result["traces"]["sigma_proxy"][0, 0], expected)


@pytest.mark.parametrize('noise_range', [None, (100, 200), (200, 300), (50000, 60000), (0, 500)])
def test_noise_exclusion_only_changes_velocity(recording, tmp_path, noise_range):
    path, mask, power, _ = recording
    bands = [(50, 350)]
    baseline = compute(recording, bands)
    filtered = estimator.compute_results(path, [mask], ['artery'], ['darkred'], bands, 3, False,
                                         noise_frequency_range_hz=noise_range)
    # Zero both signed-frequency bins in the source to independently reproduce
    # the excluded contribution to both moments, including normalization.
    clean_power = power.copy()
    if noise_range is not None:
        frequencies = baseline['frequencies_hz']
        clean_power[:, (frequencies >= noise_range[0]) & (frequencies < noise_range[1])] = 0
    with h5py.File(path, 'r+') as handle:
        handle['spectrograms'][:] = clean_power
    expected = compute(recording, bands)
    for section in ('traces', 'mean_maps'):
        for name in baseline[section]:
            reference = expected if name == 'velocity_proxy' else baseline
            np.testing.assert_allclose(filtered[section][name], reference[section][name], equal_nan=True)
    traces_only = estimator.compute_results(path, [mask], ['artery'], ['darkred'], bands, 3, False,
                                            velocity_only=True, noise_frequency_range_hz=noise_range)
    np.testing.assert_allclose(traces_only['traces']['velocity_proxy'],
                               filtered['traces']['velocity_proxy'], equal_nan=True)
    snapshot = tmp_path / 'filtered.h5'
    estimator.save_results(snapshot, filtered)
    loaded = estimator.load_results(snapshot)
    if noise_range is None:
        assert loaded['noise_frequency_range_hz'] is None
    else:
        np.testing.assert_array_equal(loaded['noise_frequency_range_hz'], noise_range)


@pytest.mark.parametrize('bounds', [(200, 100), (100, 100), (-1, 200), (0, np.inf),
                                   (np.nan, 200), (100,), (100, 200, 300)])
def test_invalid_noise_frequency_range(recording, bounds):
    path, mask, _, _ = recording
    with pytest.raises(ValueError, match='Noise frequency range'):
        estimator.compute_results(path, [mask], ['artery'], ['red'], [(50, 150)], 3,
                                  noise_frequency_range_hz=bounds)


def test_timing():
    time, timed = estimator.time_axis(dict(sampling_freq=800, batch_stride=80,
                                         output_frame_stride=160, skip_every=4), 3)
    assert timed
    np.testing.assert_allclose(time, [0, .2, .4])
    time, timed = estimator.time_axis({}, 3)
    assert not timed
    np.testing.assert_array_equal(time, [0, 1, 2])


def test_signed_difference_is_pixelwise(monkeypatch, recording):
    def background(image, mask, radius):
        result = image.copy()
        result[1, 2:4] = image[1, 2:4] + 30
        result[2, 2:4] = image[2, 2:4] - 10
        return result
    monkeypatch.setattr(estimator, 'inpaint_estimator', background)
    result = compute(recording)
    image = result['mean_maps']['velocity_proxy'][0]
    assert (image[1, 2:4] < 0).all()
    assert (image[2, 2:4] > 0).all()
    assert np.isfinite(result['traces']['velocity_proxy']).all()


@pytest.mark.parametrize('invalid', [0., np.nan])
def test_invalid_normalization(recording, invalid):
    path, _, _, _ = recording
    with h5py.File(path, 'r+') as handle:
        handle['spectrograms'][:] = invalid
    result = compute(recording)
    assert np.isnan(result['traces']['sigma_proxy']).all()
    assert np.isnan(result['mean_maps']['velocity_proxy']).all()


def test_union_without_background_support(recording):
    _, mask, _, _ = recording
    Image.fromarray(np.full((8, 12), 255, dtype=np.uint8)).save(mask)
    result = compute(recording)
    assert np.isfinite(result['traces']['sigma_proxy']).all()
    assert np.isnan(result['traces']['sigma_background']).all()
    assert np.isnan(result['traces']['velocity_proxy']).all()


def test_empty_mask_and_bad_input(recording):
    path, mask, _, _ = recording
    Image.fromarray(np.zeros((8, 12), dtype=np.uint8)).save(mask)
    with pytest.raises(ValueError, match='empty after resizing'):
        compute(recording)
    with pytest.raises(ValueError, match='radius'):
        compute(recording, radius=0)
    with h5py.File(path, 'r+') as handle:
        del handle['spectrograms']
    with pytest.raises(ValueError, match='/spectrograms'):
        compute(recording)


def test_multiple_rois_use_union(recording, monkeypatch):
    path, mask, _, _ = recording
    second = mask.with_name('second.png')
    pixels = np.zeros((4, 6), dtype=np.uint8)
    pixels[0, 0] = 255
    Image.fromarray(pixels).save(second)
    original = estimator.inpaint_estimator
    seen = []
    def capture(image, union, radius):
        seen.append(union.copy())
        return original(image, union, radius)
    monkeypatch.setattr(estimator, 'inpaint_estimator', capture)
    result = estimator.compute_results(path, [mask, second], ['a', 'b'], ['red', 'blue'],
                                       [(50, 150)], 3, False)
    for union in seen:
        np.testing.assert_array_equal(union, result['masks'].any(axis=0))
        assert union.sum() == 5


@pytest.mark.parametrize('band_count', [1, 2, 3, 4])
def test_snapshot_and_all_exports_without_sources(recording, tmp_path, monkeypatch, band_count):
    bands = [(50, 150), (150, 301), (50, 301), (50, 350)][:band_count]
    result = compute(recording, bands)
    output = tmp_path / 'exports'
    snapshot = output / 'estimator_results.h5'
    estimator.save_results(snapshot, result)
    loaded = estimator.load_results(snapshot)
    np.testing.assert_array_equal(loaded['masks'], result['masks'])
    np.testing.assert_allclose(loaded['mean_maps']['velocity_proxy'], result['mean_maps']['velocity_proxy'])
    recording[0].unlink()
    recording[1].unlink()
    monkeypatch.setattr(estimator, 'PLOT_ONLY', False)
    monkeypatch.setattr(estimator, 'OUTPUT_DIR', output)
    monkeypatch.setattr(estimator, 'FIGURE_DPI', 35)
    monkeypatch.setattr(estimator, 'SHOW_FIGURES', False)
    estimator.main(plots_only=True)
    expected = {'velocity_proxy_mean_map', 'moment_0_mean_map', 'roi_moment_0_traces',
                'roi_sigma_proxy_traces', 'sigma_background_mean_map', 'roi_masks',
                'roi_velocity_proxy_traces', 'roi_sigma_background_traces'}
    for extension in ('png', 'eps'):
        assert {p.stem for p in output.rglob(f'*.{extension}')} == expected
        assert all(p.stat().st_size > 0 for p in output.rglob(f'*.{extension}'))
    assert not plt.get_fignums()


def configure(recording, monkeypatch):
    monkeypatch.setattr(estimator, 'NOISE_FREQUENCY_RANGE_HZ', None)
    monkeypatch.setattr(estimator, 'RECORDING_PATH', recording[0])
    monkeypatch.setattr(estimator, 'MASK_PATHS', [recording[1]])
    monkeypatch.setattr(estimator, 'ROI_LABELS', ['retinal_arteries'])
    monkeypatch.setattr(estimator, 'ROI_COLORS', ['darkred'])
    monkeypatch.setattr(estimator, 'FREQUENCY_BANDS_HZ', [(50, 150)])
    monkeypatch.setattr(estimator, 'UPPER_SWEEP_F1_HZ', 50)
    monkeypatch.setattr(estimator, 'UPPER_SWEEP_F2_HZ', [150, 250, 350])
    monkeypatch.setattr(estimator, 'LOWER_SWEEP_F2_HZ', 350)
    monkeypatch.setattr(estimator, 'LOWER_SWEEP_F1_HZ', [50, 150, 250])
    monkeypatch.setattr(estimator, 'SHOW_PROGRESS', False)


def test_cache_reuses_bands_and_computes_only_missing(recording, tmp_path, monkeypatch):
    configure(recording, monkeypatch)
    snapshot = tmp_path / 'cache.h5'
    original = estimator.compute_results
    calls = []
    def capture(*args, **kwargs):
        calls.append((estimator.band_list(args[4]), kwargs.get('velocity_only', False)))
        return original(*args, **kwargs)
    monkeypatch.setattr(estimator, 'compute_results', capture)
    first = estimator.prepare_estimators(snapshot)
    assert calls[0] == ([(50., 150.)], False)
    assert len(calls[1][0]) == 4  # Deduplicated sweeps, excluding the existing primary band.
    assert calls[1][1]
    calls.clear()
    second = estimator.prepare_estimators(snapshot)
    assert calls == []
    np.testing.assert_array_equal(first['sweeps']['upper']['values'], second['sweeps']['upper']['values'])
    monkeypatch.setattr(estimator, 'UPPER_SWEEP_F2_HZ', [150, 250, 350, 301])
    estimator.prepare_estimators(snapshot)
    assert calls == [([(50., 301.)], True)]
    calls.clear()
    monkeypatch.setattr(estimator, 'FREQUENCY_BANDS_HZ', [(50, 150), (150, 350)])
    third = estimator.prepare_estimators(snapshot)
    assert calls == [([(150., 350.)], False)]  # A sweep trace cannot replace required full primary maps.
    independent = original(recording[0], [recording[1]], ['retinal_arteries'], ['darkred'],
                           [(150, 350)], 3, False)
    np.testing.assert_allclose(third['traces']['velocity_proxy'][1], independent['traces']['velocity_proxy'][0])


@pytest.mark.parametrize('change', ['source', 'mask', 'radius', 'noise_range'])
def test_cache_input_invalidation(recording, tmp_path, monkeypatch, change):
    configure(recording, monkeypatch)
    snapshot = tmp_path / 'cache.h5'
    first = estimator.prepare_estimators(snapshot)
    if change == 'source':
        with h5py.File(recording[0], 'r+') as handle:
            handle['spectrograms'][0, 1, 1, 2] += 1
    elif change == 'mask':
        pixels = np.zeros((4, 6), np.uint8)
        pixels[0, 0] = 255
        Image.fromarray(pixels).save(recording[1])
    elif change == 'noise_range':
        monkeypatch.setattr(estimator, 'NOISE_FREQUENCY_RANGE_HZ', (100, 200))
    else:
        monkeypatch.setattr(estimator, 'INPAINT_RADIUS', 4)
    second = estimator.prepare_estimators(snapshot)
    assert first['input_fingerprint'] != second['input_fingerprint']


def test_noise_exclusion_applies_to_cached_primary_and_sweeps(recording, tmp_path, monkeypatch):
    configure(recording, monkeypatch)
    snapshot = tmp_path / 'cache.h5'
    estimator.prepare_estimators(snapshot)
    monkeypatch.setattr(estimator, 'NOISE_FREQUENCY_RANGE_HZ', (100, 200))
    filtered = estimator.prepare_estimators(snapshot)
    path, mask, _, _ = recording
    for sweep in filtered['sweeps'].values():
        expected = estimator.compute_results(path, [mask], ['retinal_arteries'], ['darkred'],
            sweep['bands'].tolist(), 3, False, noise_frequency_range_hz=(100, 200))
        np.testing.assert_allclose(sweep['values'], expected['traces']['velocity_proxy'], equal_nan=True)
    def unexpected(*args, **kwargs):
        pytest.fail('unchanged noise range should reuse the cache')
    monkeypatch.setattr(estimator, 'compute_results', unexpected)
    cached = estimator.prepare_estimators(snapshot)
    np.testing.assert_allclose(cached['traces']['velocity_proxy'],
                               filtered['traces']['velocity_proxy'], equal_nan=True)


def test_legacy_snapshot_recomputed_for_half_open_bands(recording, tmp_path, monkeypatch):
    configure(recording, monkeypatch)
    legacy = compute(recording)
    legacy['roi_labels'] = ['retinal_arteries']
    for section in ('traces', 'mean_maps'):
        legacy[section]['band_power'] = legacy[section].pop('moment_0')
    snapshot = tmp_path / 'cache.h5'
    estimator.save_results(snapshot, legacy)
    original = estimator.compute_results
    calls = []
    def track_compute(*args, **kwargs):
        calls.append(kwargs.get('velocity_only', False))
        return original(*args, **kwargs)
    monkeypatch.setattr(estimator, 'compute_results', track_compute)
    result = estimator.prepare_estimators(snapshot)
    assert False in calls
    assert 'moment_0' in result['traces']
    assert 'band_power' not in result['traces']
    assert result['input_fingerprint']


def pulse_result():
    time = np.arange(0, 5, .01)
    # Upstroke maxima occur at integer seconds; positive peaks are separated by a second.
    raw = 10000 * np.sin(2 * np.pi * time)
    values = np.stack((raw, raw * 2))[:, None, :]
    return dict(time=time, timed=True, bands=np.array([[50, 150], [50, 350]]),
                roi_labels=['retinal_arteries'], traces={'velocity_proxy': values})


def test_phase_detection_cycles_gaps_and_reference_band():
    result = pulse_result()
    phase = estimator.detect_phases(result, estimator.phase_settings())
    assert phase['status'] == 'ok'
    np.testing.assert_allclose(phase['peak_times'], [1, 2, 3, 4], atol=.02)
    np.testing.assert_array_equal(phase['reference_band'], [50, 350])
    assert not np.any(phase['systole_mask'] & phase['diastole_mask'])
    for left, right in zip(phase['peak_indices'][:-1], phase['peak_indices'][1:]):
        indices = np.arange(left, right)
        split = result['time'][left] + (result['time'][right] - result['time'][left]) / 3
        np.testing.assert_array_equal(phase['systole_mask'][indices], result['time'][indices] < split)
        assert (phase['systole_mask'] | phase['diastole_mask'])[indices].all()
    assert not phase['systole_mask'][:phase['peak_indices'][0]].any()
    assert not phase['diastole_mask'][phase['peak_indices'][-1]:].any()
    result['traces']['velocity_proxy'][1, 0, 240:260] = np.nan
    gap_phase = estimator.detect_phases(result, estimator.phase_settings())
    assert not (gap_phase['systole_mask'] | gap_phase['diastole_mask'])[200:300].any()


@pytest.mark.parametrize('condition', ['flat', 'missing', 'untimed', 'short'])
def test_phase_failure_is_explicit(condition):
    result = pulse_result()
    if condition == 'flat':
        result['traces']['velocity_proxy'][:] = 1
    elif condition == 'missing':
        result['traces']['velocity_proxy'][:] = np.nan
    elif condition == 'untimed':
        result['timed'] = False
    else:
        result['time'] = result['time'][:3]
        result['traces']['velocity_proxy'] = result['traces']['velocity_proxy'][..., :3]
    phase = estimator.detect_phases(result, estimator.phase_settings())
    assert phase['status'] != 'ok'
    assert not phase['systole_mask'].any()
    assert not phase['diastole_mask'].any()


def test_phase_means_and_settings_cache(recording, tmp_path, monkeypatch):
    configure(recording, monkeypatch)
    result = estimator.prepare_estimators(tmp_path / 'cache.h5')
    phase = dict(systole_mask=np.array([True, False, False]),
                 diastole_mask=np.array([False, True, True]))
    estimator.compute_phase_spectra(result, phase, False)
    power = recording[2][:, :, result['masks'][0]].mean(axis=-1)
    frequencies = np.unique(result['frequencies_hz'])
    folded = np.stack([power[:, result['frequencies_hz'] == f].mean(axis=1) for f in frequencies], axis=1)
    np.testing.assert_array_equal(phase['frequencies_hz'], frequencies)
    np.testing.assert_allclose(phase['mean_spectra']['systole'][0], folded[0])
    np.testing.assert_allclose(phase['mean_spectra']['diastole'][0], folded[1:].mean(axis=0))
    estimator.prepare_phases(result)  # Too few frames: cache the failure diagnostic as well.
    original = estimator.detect_phases
    def unexpected(*args):
        pytest.fail('phase detection should be cached')
    monkeypatch.setattr(estimator, 'detect_phases', unexpected)
    estimator.prepare_phases(result)
    monkeypatch.setattr(estimator, 'detect_phases', original)
    before = result['phase']['fingerprint']
    monkeypatch.setattr(estimator, 'PHASE_SMOOTHING_SECONDS', .1)
    estimator.prepare_phases(result)
    assert before != result['phase']['fingerprint']


def test_sweep_defaults():
    definitions = estimator.sweep_definitions()
    assert definitions['upper'] == [(6000, value) for value in (8000, 19000, 30000, 41000, 52000)]
    assert definitions['lower'] == [(value, 52000) for value in range(6000, 50001, 2000)]


def test_new_figures_styling_and_sweep_values(recording, tmp_path, monkeypatch):
    configure(recording, monkeypatch)
    result = estimator.prepare_estimators(tmp_path / 'cache.h5')
    for sweep in result['sweeps'].values():
        independent = estimator.compute_results(recording[0], [recording[1]], ['retinal_arteries'],
            ['darkred'], sweep['bands'].tolist(), 3, False)
        np.testing.assert_allclose(sweep['values'], independent['traces']['velocity_proxy'])
    phase = estimator.detect_phases(result, estimator.phase_settings())
    phase['systole_mask'] = np.array([True, False, False])
    phase['diastole_mask'] = np.array([False, True, True])
    estimator.compute_phase_spectra(result, phase, False)
    result['phase'] = phase
    exports = estimator.plot_results(result)
    figures = {Path(key).parts[0]: figure for key, figure in exports.items()}
    try:
        assert len(figures) == 12
        for name, figure in figures.items():
            if name != 'roi_systole_diastole_spectra':
                assert all(ax.get_legend() is None for ax in figure.axes)
        assert figures['moment_0_mean_map'].axes[0].collections  # Mask outline.
        for name in ('upper', 'lower'):
            figure = figures[f'roi_velocity_proxy_{name}_frequency_sweep']
            assert figure.axes[0].get_title() == 'retinal arteries'
            assert len(figure.axes[0].lines) == 3
            assert figure.axes[-1].get_ylabel() == ('f2 (kHz)' if name == 'upper' else 'f1 (kHz)')
        assert 'systole_moment_0_mean_map' not in figures
        assert 'diastole_moment_0_mean_map' not in figures
        for ax, name in zip(figures['roi_systole_diastole_spectra'].axes, ('systole', 'diastole')):
            assert ax.get_yscale() == 'log'
            assert ax.get_legend() is not None
            np.testing.assert_allclose(ax.lines[0].get_ydata(), phase['mean_spectra'][name][0])
    finally:
        for figure in figures.values():
            plt.close(figure)
    output = tmp_path / 'exports'
    estimator.save_results(output / 'estimator_results.h5', result)
    recording[0].unlink()
    recording[1].unlink()
    monkeypatch.setattr(estimator, 'PLOT_ONLY', True)
    monkeypatch.setattr(estimator, 'OUTPUT_DIR', output)
    monkeypatch.setattr(estimator, 'FIGURE_DPI', 30)
    monkeypatch.setattr(estimator, 'SHOW_FIGURES', False)
    estimator.main()
    for extension in ('png', 'eps'):
        assert {p.parent.relative_to(output).as_posix() for p in output.rglob(f'*.{extension}')} == set(exports)
    assert not plt.get_fignums()


def test_sweep_roi_columns_and_colors():
    time = np.arange(3.)
    values = np.arange(18.).reshape(2, 3, 3)
    result = dict(time=time, timed=True, roi_labels=['arteries', 'veins', 'choroid'],
                  sweeps=dict(upper=dict(bands=np.array([[6000, 8000], [6000, 10000]]), values=values)))
    figures = estimator.plot_sweeps(result)
    try:
        figure = figures['roi_velocity_proxy_upper_frequency_sweep']
        assert len(figure.axes) == 4  # Three ROI columns and the colorbar.
        for r, ax in enumerate(figure.axes[:3]):
            assert ax.get_title() == result['roi_labels'][r]
            for b, line in enumerate(ax.lines):
                np.testing.assert_allclose(line.get_ydata(), values[b, r] * estimator.velocity_scale(result))
                np.testing.assert_array_equal(line.get_color(), figure.axes[0].lines[b].get_color())
        assert figure.axes[-1].get_ylim() == (8, 10)
    finally:
        for figure in figures.values():
            plt.close(figure)


def test_phase_derivative_height_threshold():
    result = pulse_result()
    settings = estimator.phase_settings()
    assert settings['min_derivative_hz_per_second'] == 60000
    result['traces']['velocity_proxy'] *= .1
    phase = estimator.detect_phases(result, settings)
    assert phase['peak_indices'].size == 0
    assert not phase['systole_mask'].any()
    assert not phase['diastole_mask'].any()


def test_velocity_units_and_per_mask_exports(recording):
    result = compute(recording)
    assert estimator.velocity_scale(result) * 1000 == pytest.approx(8.52)
    result['parameters']['wavelength'] = 800e-9
    result['masks'] = np.repeat(result['masks'], 2, axis=0)
    result['roi_labels'] = ['artery', 'vein']
    result['roi_colors'] = ['red', 'green']
    result['traces'] = {name: np.repeat(values, 2, axis=1) for name, values in result['traces'].items()}
    figures = estimator.plot_results(result)
    try:
        assert len(figures) == 16
        for label in ('artery', 'vein'):
            figure = figures[f'roi_velocity_proxy_traces/{label}']
            ax = figure.axes[0]
            assert ax.get_xlabel() == 'time (s)'
            assert ax.get_ylabel() == 'velocity proxy (mm/s)'
            np.testing.assert_allclose(ax.lines[0].get_ydata(),
                                       result['traces']['velocity_proxy'][0, 0] * .008)
        for figure in figures.values():
            width, height = figure.get_size_inches()
            assert width / height == pytest.approx(estimator.GOLDEN_RATIO)
            assert all('ROI mean' not in ax.get_ylabel() for ax in figure.axes)
    finally:
        for figure in figures.values():
            plt.close(figure)


def test_moment0ff_average_and_mixed_overlay(recording, tmp_path):
    result = compute(recording)
    background = np.arange(48.).reshape(2, 4, 6)
    background[0, 0, 0] = np.nan
    with h5py.File(recording[0], 'r+') as handle:
        handle['moment0ff'] = background
    estimator.prepare_mask_background(result)
    np.testing.assert_allclose(result['mask_background'], np.nanmean(background, axis=0))
    first = np.zeros((4, 6), bool)
    second = first.copy()
    first[1, 2:4] = True
    second[1:3, 3] = True
    result.update(masks=np.array([first, second]), roi_labels=['a', 'b'],
                  roi_colors=['#0072B2', '#D55E00'], inpaint_radius=1)
    composite = estimator.mask_overlay_image(result)
    # Unknown ROI labels mix their individual intensity colormaps equally.
    mean = result['mask_background']
    gray = (mean[1, 3] - mean.min()) / (mean.max() - mean.min())
    index = int(np.floor(gray * 255 + .5))
    mixed = (estimator.eyeflow_colormap('custom', np.array([0, 114, 178]) / 255)[index] +
             estimator.eyeflow_colormap('custom', np.array([213, 94, 0]) / 255)[index]) / 2
    np.testing.assert_allclose(composite[1, 3], mixed)
    neighbors = estimator.inpainting_neighborhood(result['masks'], 1)
    assert neighbors[0, 2]
    assert not neighbors[1, 3]  # Mask interiors are never green.
    annotated = estimator.mask_overlay_image(result, neighbors=True)
    np.testing.assert_allclose(annotated[1, 3], composite[1, 3])
    assert annotated[0, 2, 1] > annotated[0, 2, 0]  # Green support preserves intensity.
    assert annotated[0, 2, 1] == pytest.approx(1, abs=.005)
    selected = dict(result, masks=first[None], roi_labels=['a'], roi_colors=['#0072B2'],
                    inpainting_masks=result['masks'])
    plain = estimator.mask_overlay_image(selected)
    highlighted = estimator.mask_overlay_image(selected, neighbors=True)
    np.testing.assert_allclose(highlighted[2, 3], plain[2, 3])  # Other mask is excluded.
    np.testing.assert_allclose(highlighted[3, 3], plain[3, 3])  # Only this mask's neighbors.
    snapshot = tmp_path / 'overlay.h5'
    estimator.save_results(snapshot, result)
    recording[0].unlink()
    loaded = estimator.load_results(snapshot)
    figures = estimator.plot_mask_overlays(loaded)
    try:
        assert set(figures) == {'moment0ff_masks', 'moment0ff_masks_inpainting'}
        for name, figure in figures.items():
            for extension in ('png', 'eps'):
                path = tmp_path / f'{name}.{extension}'
                figure.savefig(path)
                assert path.stat().st_size > 0
    finally:
        for figure in figures.values():
            plt.close(figure)


def test_full_resolution_overlay_preserves_native_details_offline(recording, tmp_path):
    result = compute(recording)
    result['roi_labels'] = ['retinal_arteries']
    result['mask_background'] = np.arange(24.).reshape(4, 6)
    with Image.open(recording[1]) as image:
        native = np.asarray(image.resize((96, 64), Image.Resampling.NEAREST)).copy()
    native[20, 10] = 255  # Fine feature absent from the estimator mask.
    Image.fromarray(native).save(recording[1])
    assert estimator.prepare_full_resolution_masks(result)
    np.testing.assert_array_equal(result['full_resolution_masks'][0], native > 0)
    snapshot = tmp_path / 'native.h5'
    estimator.save_results(snapshot, result)
    recording[0].unlink()
    recording[1].unlink()
    loaded = estimator.load_results(snapshot)
    assert not estimator.prepare_full_resolution_masks(loaded)  # Already cached.
    composite = estimator.mask_overlay_image(loaded, neighbors=True, full_resolution=True)
    assert composite.shape == (64, 96, 3)
    assert composite[20, 10, 0] > composite[20, 10, 1]  # Native fine feature is red.
    # Within the same vessel, brighter grayscale pixels retain greater brightness.
    assert composite[40, 40].sum() > composite[25, 40].sum()
    figures = estimator.plot_results(loaded)
    try:
        key = 'moment0ff_masks_inpainting_full_resolution/all_masks'
        assert key in figures
        assert not any(name.endswith('/retinal_arteries') and 'full_resolution' in name for name in figures)
        ax = figures[key].axes[0]
        np.testing.assert_array_equal(ax.images[0].get_array(), composite)
        assert ax.get_legend() is None
        assert not ax.get_title()
        directory = tmp_path / key
        directory.mkdir(parents=True)
        stem = key.split('/')[0]
        (directory / f'{stem}.eps').write_text('superseded EPS')
        estimator.save_figure_exports(tmp_path, key, figures[key])
        assert not (directory / f'{stem}.eps').exists()
        with Image.open(directory / f'{stem}.png') as image:
            assert image.mode == 'RGB'
            assert image.size == (96, 64)  # Exact source pixels, without margins or annotations.
            np.testing.assert_array_equal(np.asarray(image), np.rint(composite * 255).astype(np.uint8))
    finally:
        for figure in figures.values():
            plt.close(figure)


def test_anatomical_colors_follow_labels():
    result = dict(roi_labels=['choroidal_arteries', 'retinal_veins', 'retinal_arteries'],
                  roi_colors=['black'] * 3)
    assert estimator.roi_plot_colors(result) == ['#FFFF00', '#0000FF', '#FF0000']
    assert estimator.NEIGHBOR_COLOR == '#00FF00'


@pytest.mark.parametrize('kind, anchors', [
    ('artery', [(0, 0, 0), (1, 0, 0), (1, 1, 0), (1, 1, 1)]),
    ('vein', [(0, 0, 0), (0, 0, 1), (0, 1, 1), (1, 1, 1)]),
    ('overlap', [(0, 0, 0), (.5, 0, .5), (1, 0, 1), (1, 1, 1)]),
])
def test_eyeflow_colormap_anchors(kind, anchors):
    colors = estimator.eyeflow_colormap(kind)
    assert colors.shape == (256, 3)
    np.testing.assert_allclose(colors[[0, 84, 170, 255]], anchors, atol=.005)
    neighbors = estimator.eyeflow_colormap('neighbors')
    np.testing.assert_allclose(neighbors[[0, -1]], [(0, 1, 0), (1, 1, 1)], atol=.005)


def test_eyeflow_artery_vein_overlap_is_purple():
    result = dict(mask_background=np.array([[0., 1 / 3, 1.]]),
                  masks=np.array([[[False, True, False]], [[False, True, False]]]),
                  roi_labels=['retinal_arteries', 'retinal_veins'], roi_colors=['red', 'blue'])
    rgb = estimator.mask_overlay_image(result)
    np.testing.assert_allclose(rgb[0, 1], [.5, 0, .5], atol=.005)
