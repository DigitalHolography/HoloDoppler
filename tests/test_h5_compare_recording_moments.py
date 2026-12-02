"""Synthetic checks for offline recording comparison figures."""
import importlib.util
import json
from pathlib import Path

import h5py
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image
import pytest


spec = importlib.util.spec_from_file_location('recording_moments',
    Path(__file__).resolve().parents[1] / 'scripts/h5_exploration/h5_compare_recording_moments.py')
viewer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(viewer)


@pytest.fixture
def recording(tmp_path):
    source = tmp_path / 'recording.cine'
    source.touch()
    folder = tmp_path / 'recording/recording_HD/h5'
    folder.mkdir(parents=True)
    path = folder / 'output.h5'
    spectrum = np.arange(8 * 2 * 3, dtype=float).reshape(8, 2, 3) + 1
    moment = np.arange(3 * 2 * 3, dtype=float).reshape(3, 2, 3)
    with h5py.File(path, 'w') as handle:
        handle['HD_parameters'] = json.dumps(dict(sampling_freq=800, skip_every=2,
            batch_stride=80, low_freq=100, high_freq=200))
        handle['averaged_spectrogram'] = spectrum
        handle['moment0_range_7_5e1_100.0'] = moment
        handle['moment0'] = moment + 100
    mask = tmp_path / 'roi.png'
    Image.fromarray(np.array([[255, 0, 0], [255, 0, 0]], dtype=np.uint8)).save(mask)
    return source, path, mask, spectrum, moment


@pytest.mark.parametrize('mode', viewer.MODES)
def test_raw_moments_and_trace_matching(recording, mode):
    source, path, mask, spectrum, moment = recording
    bands = [(50, 100), (100, 200), (1, 2)]
    entry = viewer.load_recording(source, [mask], bands, mode)
    f = np.fft.fftfreq(8, d=1 / 400)
    selected = (np.abs(f) > 50) & (np.abs(f) < 100)
    weights = np.abs(f) if mode == 'moment1_absolutehz' else f ** int(mode[-1])
    np.testing.assert_allclose(entry['images'][0],
        (spectrum[selected] * weights[selected, None, None]).sum(axis=0))
    assert entry['traces'][0]['dataset'] == 'moment0_range_7_5e1_100.0'
    np.testing.assert_allclose(entry['traces'][0]['values'][0], moment[:, :, 0].mean(axis=1))
    np.testing.assert_allclose(entry['traces'][0]['time'], [0, .1, .2])
    assert entry['traces'][1]['dataset'] == 'moment0'
    assert entry['traces'][2] is None
    assert not entry['selections'][2].any()
    assert entry['fs'] == 400
    assert 'subsampled: 800/2' in viewer.row_label(entry)


@pytest.mark.parametrize('n', [7, 8])
def test_fold_counts_each_bin_once(n):
    values = np.arange(n) + 1
    f, folded = viewer.fold_spectrum(values, 800)
    assert folded.sum() == values.sum()
    assert folded[0] == values[0]
    np.testing.assert_array_equal(folded[1:(n - 1) // 2 + 1],
        values[1:(n - 1) // 2 + 1] + values[-((n - 1) // 2):][::-1])
    if n % 2 == 0:
        assert folded[-1] == values[n // 2]


def test_masks_resolution_and_validation(recording, tmp_path):
    source, path, mask, *_ = recording
    assert viewer.resolve_h5(source) == path
    assert viewer.resolve_h5(path) == path
    with pytest.raises(ValueError, match='does not match'):
        viewer.load_mask(mask, (3, 3))
    for value, message in [(0, 'empty')]:
        bad = tmp_path / f'{value}.png'
        Image.fromarray(np.full((2, 3), value, dtype=np.uint8)).save(bad)
        with pytest.raises(ValueError, match=message):
            viewer.load_mask(bad, (2, 3))
    (path.parent / 'other.h5').touch()
    with pytest.raises(ValueError, match='exactly one'):
        viewer.resolve_h5(source)


@pytest.mark.parametrize('pixels', [
    np.array([[0, 1, 128], [255, 0, 2]], dtype=np.uint8),
    np.array([[[0, 0, 0], [1, 0, 0], [0, 128, 0]],
              [[0, 0, 255], [0, 0, 0], [2, 2, 2]]], dtype=np.uint8),
])
def test_nonzero_mask_pixels_are_roi(tmp_path, pixels):
    path = tmp_path / 'nonbinary.png'
    Image.fromarray(pixels).save(path)
    np.testing.assert_array_equal(viewer.load_mask(path, (2, 3)),
                                 [[False, True, True], [True, False, True]])


def test_missing_metadata_and_bad_shapes(recording):
    source, path, mask, *_ = recording
    with h5py.File(path, 'r+') as handle:
        parameters = json.loads(handle['HD_parameters'][()])
        del parameters['batch_stride']
        del handle['HD_parameters']
        handle['HD_parameters'] = json.dumps(parameters)
    entry = viewer.load_recording(source, [mask], [(50, 100)])
    assert not entry['traces'][0]['timed']
    np.testing.assert_array_equal(entry['traces'][0]['time'], [0, 1, 2])
    with h5py.File(path, 'r+') as handle:
        del handle['moment0_range_7_5e1_100.0']
        handle['moment0_range_7_5e1_100.0'] = np.zeros((2, 2))
    with pytest.raises(ValueError, match='must have shape'):
        viewer.load_recording(source, [mask], [(50, 100)])
    with h5py.File(path, 'r+') as handle:
        del handle['averaged_spectrogram']
    with pytest.raises(KeyError):
        viewer.load_recording(source, [mask], [(50, 100)])


@pytest.mark.parametrize('bands,scale', [([(40, 110)], 'loglog'),
                                      ([(40, 110), (300, 500)], 'linear')])
def test_figures_sort_and_exports(recording, tmp_path, bands, scale):
    source, _, mask, *_ = recording
    entry = viewer.load_recording(source, [mask], bands)
    faster = dict(entry, fs=800, label='faster', skip=1)
    figures = viewer.plot_figures([entry, faster], bands, [mask], scale=scale)
    try:
        assert 'faster' in figures['moment_images'].axes[0].get_ylabel()
        axes = figures['moment_images'].axes
        assert axes[0].images[0].get_clim() == axes[len(bands)].images[0].get_clim()
        paths = viewer.save_figures(figures, tmp_path / 'exports')
        assert len(paths) == 30
        assert all(p.stat().st_size > 100 for p in paths)
    finally:
        for figure in figures.values():
            plt.close(figure)


def test_cli_single_panel(recording, tmp_path):
    source, _, mask, *_ = recording
    viewer.main([str(source), '--mask', str(mask), '--band', '50', '100',
                 '--output-dir', str(tmp_path / 'cli'), '--no-show'])
    assert len(list((tmp_path / 'cli').iterdir())) == 30


@pytest.mark.parametrize('bands', [[], [(0, 0)], [(-1, 2)], [(0, np.inf)]])
def test_invalid_bands(bands):
    with pytest.raises(ValueError):
        viewer.validate_bands(bands)


def test_recording_masks_align_tags_and_use_different_pixels(recording, tmp_path):
    source, _, mask, spectrum, moment = recording
    artery_a = tmp_path / 'a_retinal_arteries.png'
    artery_b = tmp_path / 'b_RETINAL_ARTERIES.png'
    vein_b = tmp_path / 'b_retinal_veins.png'
    with Image.open(mask) as image:
        image.save(artery_a)
        image.save(vein_b)
    Image.fromarray(np.array([[0, 0, 255], [0, 0, 255]], dtype=np.uint8)).save(artery_b)
    sets, labels = viewer.prepare_mask_sets([source, source], [],
        [[artery_a], [vein_b, artery_b]])
    assert labels == ['retinal_arteries', 'retinal_veins']
    assert sets == [[artery_a, None], [artery_b, vein_b]]
    a, b = [viewer.load_recording(source, paths, [(50, 100)]) for paths in sets]
    np.testing.assert_allclose(a['traces'][0]['values'][0], moment[:, :, 0].mean(axis=1))
    np.testing.assert_allclose(b['traces'][0]['values'][0], moment[:, :, 2].mean(axis=1))
    np.testing.assert_allclose(b['spectra'][0][1],
        viewer.fold_spectrum(spectrum[:, :, 2].mean(axis=1), b['fs'])[1])
    assert np.isnan(a['traces'][0]['values'][1]).all()
    a['label'], b['label'], b['fs'] = 'a', 'b', 800
    figures = viewer.plot_figures([a, b], [(50, 100)], labels)
    try:
        axes = figures['roi_spectra'].axes
        assert len(axes) == 2
        assert axes[0].get_title().startswith('b\n')
        assert axes[1].get_title().startswith('a\n')
        assert len(axes[0].lines) == 2
        assert [line.get_label() for line in axes[0].lines] == labels
        assert axes[0].lines[0].get_color() == axes[1].lines[0].get_color()
        assert axes[1].lines[1].get_label() == 'retinal_veins (ROI mask unavailable)'
        np.testing.assert_array_equal(axes[0].lines[0].get_ydata(), b['spectra'][0][1][1:])
        traces = figures['roi_time_traces'].axes
        np.testing.assert_allclose(traces[0].lines[0].get_ydata(), b['traces'][0]['values'][0])
    finally:
        for figure in figures.values():
            plt.close(figure)


@pytest.mark.parametrize('sets,tags,message', [
    ([['a_retinal_arteries.png']], viewer.ROI_TAGS, 'one --mask-set'),
    ([['a_retinal_arteries.png', 'b_retinal_arteries.png'], []], viewer.ROI_TAGS, 'duplicate masks'),
    ([['a_unknown.png'], []], viewer.ROI_TAGS, 'exactly one ROI tag'),
    ([['a_retinal_arteries_retinal_veins.png'], []], viewer.ROI_TAGS, 'exactly one ROI tag'),
    ([[], []], ['a', 'A'], 'unique'),
])
def test_mask_set_errors(sets, tags, message):
    with pytest.raises(ValueError, match=message):
        viewer.prepare_mask_sets(['a.cine', 'b.cine'], [], sets, tags)


def test_custom_tags_and_shared_compatibility():
    sets, labels = viewer.prepare_mask_sets(['a', 'b'], [],
        [['a_optic_disc.png'], ['b_optic_disc.png']], ['optic_disc'])
    assert labels == ['optic_disc']
    assert sets == [['a_optic_disc.png'], ['b_optic_disc.png']]
    assert viewer.prepare_mask_sets(['a', 'b'], ['roi.png']) == (
        [['roi.png'], ['roi.png']], ['roi'])


@pytest.mark.parametrize('use_config', [False, True])
def test_mask_sets_cli_and_startup_mapping(recording, tmp_path, monkeypatch, use_config):
    source, _, mask, *_ = recording
    artery = tmp_path / 'a_retinal_arteries.png'
    with Image.open(mask) as image:
        image.save(artery)
    captured = {}

    def capture(figures, output):
        captured['title'] = figures['roi_spectra'].axes[0].get_title()
        return []

    monkeypatch.setattr(viewer, 'save_figures', capture)
    args = [str(source), '--band', '50', '100', '--no-show']
    if use_config:
        monkeypatch.setattr(viewer, 'MASK_PATHS_BY_RECORDING', {str(source): [artery]})
    else:
        args += ['--mask-set', str(artery)]
    viewer.main(args)
    assert captured['title'].startswith(source.stem + '\n')


@pytest.mark.parametrize('fs,n', [(37000, 256), (74000, 512), (111000, 768)])
def test_strict_bands_match_pipeline(recording, fs, n):
    from holodoppler.core.filtering import frequency_symmetric_filtering
    import scipy.fft

    source, path, mask, *_ = recording
    bands = [(1000, 6000), (6000, 18500), (18500, 37000), (37000, 51000)]
    with h5py.File(path, 'r+') as handle:
        del handle['HD_parameters']
        handle['HD_parameters'] = json.dumps(dict(sampling_freq=fs, skip_every=1))
        del handle['averaged_spectrogram']
        handle['averaged_spectrogram'] = np.ones((n, 2, 3))
    entry = viewer.load_recording(source, [mask], bands)
    for j, (low, high) in enumerate(bands):
        expected, _ = frequency_symmetric_filtering(np, scipy.fft, n, fs, low, high)
        np.testing.assert_array_equal(entry['selections'][j], expected)
        np.testing.assert_array_equal(entry['images'][j], np.full((2, 3), expected.sum()))
    for left, right in zip(entry['selections'], entry['selections'][1:]):
        assert not (left & right).any()


def test_pixelwise_estimator_formulas_and_finite_roi_means():
    m0 = np.array([[1., 3.], [2., 4.]])
    m1 = np.array([[2., 12.], [-4., 4.]])
    m2 = np.array([[9., 12.], [32., 100.]])
    maps = viewer.estimator_maps({0: m0, 1: m1, 2: m2})
    np.testing.assert_allclose(maps['f_avg'], m1 / m0)
    np.testing.assert_allclose(maps['f_rms'], np.sqrt(m2 / m0))
    np.testing.assert_allclose(maps['sigma_proxy'], np.sqrt(m2 / m0.mean()))
    np.testing.assert_allclose(maps['mu_proxy'], m1 / m0.mean())
    full = np.ones(m0.shape, bool)
    assert viewer.roi_means(maps['f_avg'], [full])[0] != m1.mean() / m0.mean()
    np.testing.assert_allclose(viewer.roi_means(np.array([[np.nan, 2], [4, np.inf]]), [full]), [3])
    assert np.isnan(viewer.roi_means(m0, [None])[0])


def test_invalid_estimator_inputs_and_partial_requirements():
    moments = {0: np.array([[0., -1.], [2., 3.]]),
               1: np.array([[1., 1.], [np.inf, -6.]]),
               2: np.array([[0., 1.], [-1., 12.]])}
    maps = viewer.estimator_maps(moments)
    assert np.isnan(maps['f_avg'][0]).all()
    assert np.isnan(maps['f_avg'][1, 0])
    assert maps['f_avg'][1, 1] == -2
    assert np.isnan(maps['f_rms'][1, 0])
    assert maps['f_rms'][1, 1] == 2
    assert np.isnan(maps['sigma_proxy'][1, 0])
    assert set(viewer.estimator_maps({0: moments[0], 1: moments[1]})) == {'f_avg', 'mu_proxy'}
    assert viewer.estimator_maps({1: moments[1]}) == {}
    moments[0][:] = 0
    assert all(np.isnan(image).all() for image in viewer.estimator_maps(moments).values())


def test_telea_uses_union_and_invalid_pixels(monkeypatch):
    import cv2

    image = np.arange(25, dtype=float).reshape(5, 5)
    image[0, 0] = np.nan
    union = np.zeros((5, 5), bool)
    union[2, 1:4] = True
    calls = []

    def fake_inpaint(source, mask, radius, method):
        calls.append((source, mask, radius, method))
        return np.full_like(source, 7)

    monkeypatch.setattr(cv2, 'inpaint', fake_inpaint)
    filled = viewer.inpaint_estimator(image, union, 4.5)
    source, mask, radius, method = calls[0]
    assert source.dtype == np.float32
    np.testing.assert_array_equal(mask, union | ~np.isfinite(image))
    assert radius == 4.5 and method == cv2.INPAINT_TELEA
    assert np.isfinite(source).all()
    np.testing.assert_array_equal(filled[mask == 0], image[mask == 0])
    assert np.all(filled[mask > 0] == 7)
    assert np.isnan(viewer.estimator_difference(image, filled)[0, 0])
    assert np.isnan(viewer.inpaint_estimator(image, np.ones((5, 5), bool))).all()


def test_telea_real_smoke_and_radius_validation():
    image = np.arange(81, dtype=float).reshape(9, 9)
    mask = np.zeros(image.shape, bool)
    mask[3:6, 3:6] = True
    filled = viewer.inpaint_estimator(image, mask)
    assert np.isfinite(filled).all()
    np.testing.assert_array_equal(filled[~mask], image[~mask])
    for radius in (0, -1, np.inf, np.nan):
        with pytest.raises(ValueError, match='radius'):
            viewer.inpaint_estimator(image, mask, radius)


def add_estimator_moments(path):
    m0 = np.arange(18, dtype=float).reshape(3, 2, 3) + 1
    m1 = m0 * np.array([[1, 2, 3], [-2, 1, -3]])
    m2 = m0 * np.array([[4, 9, 16], [25, 36, 49]])
    with h5py.File(path, 'r+') as handle:
        handle['moment0_range_7_5e1_100.0'][:] = m0
        handle['moment1_range_3_50.0_1e2'] = m1
        handle['moment2_range_0_50_100'] = m2
    return m0, m1, m2


def test_streamed_estimators_and_background_difference(recording, tmp_path, monkeypatch):
    source, path, mask, *_ = recording
    moments = add_estimator_moments(path)
    second = tmp_path / 'second.png'
    second_mask = np.array([[True, True, False], [False, False, False]])
    Image.fromarray(second_mask.astype(np.uint8) * 255).save(second)
    masks = [viewer.load_mask(mask, (2, 3)), second_mask]
    union = masks[0] | masks[1]
    calls = []

    def fake_inpaint(image, combined, radius):
        np.testing.assert_array_equal(combined, union)
        calls.append(radius)
        return image - 2

    monkeypatch.setattr(viewer, 'inpaint_estimator', fake_inpaint)
    entry = viewer.load_recording(source, [mask, second], [(50, 100)], inpaint_radius=5)
    assert calls == [5] * 12
    np.testing.assert_allclose(entry['moment1_traces'][0]['values'][0], moments[1][:, :, 0].mean(axis=1))
    for name in viewer.ESTIMATOR_REQUIREMENTS:
        for t in range(3):
            image = viewer.estimator_maps({order: data[t] for order, data in enumerate(moments)})[name]
            np.testing.assert_allclose(entry['estimator_traces'][name][0]['values'][:, t],
                                       viewer.roi_means(image, masks))
        np.testing.assert_allclose(entry['corrected_traces'][name][0]['values'], 2)
        np.testing.assert_allclose(entry['background_traces'][name][0]['values'],
                                   entry['estimator_traces'][name][0]['values'] - 2)
        np.testing.assert_allclose(entry['estimator_traces'][name][0]['time'], [0, .1, .2])
    figures = viewer.plot_figures([entry], [(50, 100)], ['first', 'second'])
    try:
        assert len(figures) == 16
        assert 'roi_moment1_time_traces' in figures
        for name in viewer.ESTIMATOR_REQUIREMENTS:
            ax = figures[f'roi_{name}'].axes[0]
            assert ax.get_yscale() == 'linear'
            assert len(ax.lines) == 2
            np.testing.assert_allclose(ax.lines[0].get_ydata(),
                                      entry['estimator_traces'][name][0]['values'][0])
            corrected_ax = figures[f'roi_{name}_minus_inpainted'].axes[0]
            np.testing.assert_allclose(corrected_ax.lines[0].get_ydata(), 2)
            background_ax = figures[f'roi_{name}_inpainted_background'].axes[0]
            np.testing.assert_allclose(background_ax.lines[0].get_ydata(),
                                       entry['background_traces'][name][0]['values'][0])
            assert background_ax.lines[0].get_color() == ax.lines[0].get_color()
        paths = viewer.save_figures({key: figures[key] for key in (
            'roi_f_avg_minus_inpainted', 'roi_f_avg_inpainted_background')},
                                    tmp_path / 'estimators')
        assert len(paths) == 4
        assert all(p.stat().st_size > 100 for p in paths)
    finally:
        for figure in figures.values():
            plt.close(figure)


def test_missing_moments_full_mask_and_incompatible_frames(recording, tmp_path):
    source, path, mask, *_ = recording
    add_estimator_moments(path)
    full_mask = tmp_path / 'full.png'
    Image.fromarray(np.full((2, 3), 255, np.uint8)).save(full_mask)
    entry = viewer.load_recording(source, [full_mask], [(50, 100)])
    for name in viewer.ESTIMATOR_REQUIREMENTS:
        assert np.isfinite(entry['estimator_traces'][name][0]['values']).all()
        assert np.isnan(entry['corrected_traces'][name][0]['values']).all()
        assert np.isnan(entry['background_traces'][name][0]['values']).all()
    with h5py.File(path, 'r+') as handle:
        del handle['moment2_range_0_50_100']
    entry = viewer.load_recording(source, [mask], [(50, 100)])
    assert entry['estimator_traces']['f_rms'] == [None]
    assert entry['estimator_traces']['sigma_proxy'] == [None]
    assert entry['background_traces']['f_rms'] == [None]
    assert entry['estimator_traces']['f_avg'][0] is not None
    with h5py.File(path, 'r+') as handle:
        del handle['moment1_range_3_50.0_1e2']
        handle['moment1_range_3_50.0_1e2'] = np.ones((2, 2, 3))
    with pytest.raises(ValueError, match='incompatible moment shapes'):
        viewer.load_recording(source, [mask], [(50, 100)])


def test_unqualified_moment_fallback_checks_bounds(recording):
    _, path, *_ = recording
    with h5py.File(path, 'r+') as handle:
        handle['moment1'] = np.ones((3, 2, 3))
        parameters = json.loads(handle['HD_parameters'][()])
        assert viewer.matching_moment(handle, parameters, (100, 200), 1) == 'moment1'
        assert viewer.matching_moment(handle, parameters, (50, 100), 1) is None
