"""Numerical and export checks for time-dependent spectrogram estimators."""
import json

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


def test_snapshot_and_all_exports_without_sources(recording, tmp_path, monkeypatch):
    result = compute(recording, [(50, 150), (150, 301)])
    output = tmp_path / 'exports'
    snapshot = output / 'estimator_results.h5'
    estimator.save_results(snapshot, result)
    loaded = estimator.load_results(snapshot)
    np.testing.assert_array_equal(loaded['masks'], result['masks'])
    np.testing.assert_allclose(loaded['mean_maps']['velocity_proxy'], result['mean_maps']['velocity_proxy'])
    recording[0].unlink()
    recording[1].unlink()
    monkeypatch.setattr(estimator, 'PLOT_ONLY', True)
    monkeypatch.setattr(estimator, 'OUTPUT_DIR', output)
    monkeypatch.setattr(estimator, 'FIGURE_DPI', 35)
    monkeypatch.setattr(estimator, 'SHOW_FIGURES', False)
    estimator.main()
    expected = {'velocity_proxy_mean_map', 'moment_0_mean_map', 'roi_moment_0_traces',
                'roi_sigma_proxy_traces', 'sigma_background_mean_map', 'roi_masks',
                'roi_velocity_proxy_traces', 'roi_sigma_background_traces'}
    for extension in ('png', 'eps'):
        assert {p.stem for p in output.glob(f'*.{extension}')} == expected
        assert all(p.stat().st_size > 0 for p in output.glob(f'*.{extension}'))
    assert not plt.get_fignums()


def configure(recording, monkeypatch):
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


@pytest.mark.parametrize('change', ['source', 'mask', 'radius'])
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
    else:
        monkeypatch.setattr(estimator, 'INPAINT_RADIUS', 4)
    second = estimator.prepare_estimators(snapshot)
    assert first['input_fingerprint'] != second['input_fingerprint']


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
    raw = np.sin(2 * np.pi * time)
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
    estimator.compute_phase_maps(result, phase, False)
    power = recording[2][:, [1, 7]].sum(axis=1)
    np.testing.assert_allclose(phase['mean_maps']['systole'][0], power[0])
    np.testing.assert_allclose(phase['mean_maps']['diastole'][0], power[1:].mean(axis=0))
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
    assert definitions['upper'] == [(6000, value) for value in range(8000, 52001, 2000)]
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
    estimator.compute_phase_maps(result, phase, False)
    result['phase'] = phase
    figures = estimator.plot_results(result)
    try:
        assert len(figures) == 13
        for figure in figures.values():
            assert all(ax.get_legend() is None for ax in figure.axes)
        assert not figures['moment_0_mean_map'].axes[0].collections
        for name in ('upper', 'lower'):
            figure = figures[f'roi_velocity_proxy_{name}_frequency_sweep']
            assert figure.axes[0].get_title() == 'retinal_arteries'
            assert len(figure.axes[0].lines) == 3
            assert figure.axes[-1].get_ylabel() == ('f2 (kHz)' if name == 'upper' else 'f1 (kHz)')
        systole = figures['systole_moment_0_mean_map'].axes[0].images[0]
        diastole = figures['diastole_moment_0_mean_map'].axes[0].images[0]
        assert systole.get_clim() == diastole.get_clim()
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
        assert {p.stem for p in output.glob(f'*.{extension}')} == set(figures)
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
                np.testing.assert_array_equal(line.get_ydata(), values[b, r])
                np.testing.assert_array_equal(line.get_color(), figure.axes[0].lines[b].get_color())
        assert figure.axes[-1].get_ylim() == (8, 10)
    finally:
        for figure in figures.values():
            plt.close(figure)
