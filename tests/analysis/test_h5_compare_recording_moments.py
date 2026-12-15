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
    Path(__file__).resolve().parents[2] / 'scripts/h5_exploration/h5_compare_recording_moments.py')
viewer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(viewer)


@pytest.fixture(autouse=True)
def isolated_default_cache(tmp_path, monkeypatch):
    cache_datasets = viewer.cache_datasets

    def isolated(path, bands, cache_dir=viewer.CACHE_DIR, **options):
        if cache_dir == viewer.CACHE_DIR:
            cache_dir = tmp_path / 'default_cache'
        return cache_datasets(path, bands, cache_dir, **options)

    monkeypatch.setattr(viewer, 'cache_datasets', isolated)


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
    selected = (np.abs(f) >= 50) & (np.abs(f) < 100)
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


@pytest.mark.parametrize('use_cache', [False, True])
def test_adjacent_moment_ranges_are_summed_before_estimators(recording, tmp_path, monkeypatch, use_cache):
    source, path, mask, *_ = recording
    with h5py.File(path, 'r+') as handle:
        del handle['HD_parameters']
        handle['HD_parameters'] = json.dumps(dict(sampling_freq=100000, batch_stride=80))
        for order, values in enumerate(((2., 3.), (4., 15.), (8., 75.))):
            for index, (low, high) in enumerate(((6000, 18500), (18500, 37000))):
                handle[f'moment{order}_range_{index}_{low}_{high}'] = np.full((3, 2, 3), values[index])
    cache_dir = tmp_path / 'combined_cache' if use_cache else None
    entry = viewer.load_recording(source, [mask], [(6000, 37000)],
                                  cache_dir=cache_dir, plots=['moment0', 'f_avg', 'f_rms'],
                                  progress=False)
    np.testing.assert_allclose(entry['traces'][0]['values'], 5)
    np.testing.assert_allclose(entry['estimator_traces']['f_avg'][0]['values'], 19 / 5)
    np.testing.assert_allclose(entry['estimator_traces']['f_rms'][0]['values'], np.sqrt(83 / 5))
    if use_cache:
        # A combined range must also work from cached components alone.
        def forbid_source(*args, **kwargs):
            raise AssertionError('Combined range must reuse cached components')

        monkeypatch.setattr(h5py, 'File', forbid_source)
        again = viewer.load_recording(source, [mask], [(6000, 37000)], cache_dir=cache_dir,
                                      plots=['f_rms'], progress=False)
        np.testing.assert_allclose(again['estimator_traces']['f_rms'][0]['values'], np.sqrt(83 / 5))


def test_adjacent_ranges_prefer_exact_and_reject_gaps():
    names = {'moment0_range_0_6000_18500', 'moment0_range_1_18500_37000'}
    assert len(viewer.matching_moment_parts(names, {}, (6000, 37000))) == 2
    assert not viewer.matching_moment_parts(names, {}, (6000, 51000))
    names.add('moment0_range_2_6000_37000')
    assert viewer.matching_moment_parts(names, {}, (6000, 37000)) == ('moment0_range_2_6000_37000',)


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
        viewer.load_recording(source, [mask], [(50, 100)], refetch=True)
    with h5py.File(path, 'r+') as handle:
        del handle['averaged_spectrogram']
    with pytest.raises(KeyError):
        viewer.load_recording(source, [mask], [(50, 100)], refetch=True)


@pytest.mark.parametrize('bands,scale', [([(40, 110)], 'loglog'),
                                      ([(40, 110), (300, 500)], 'linear')])
def test_figures_sort_and_exports(recording, tmp_path, bands, scale):
    source, _, mask, *_ = recording
    entry = viewer.load_recording(source, [mask], bands)
    faster = dict(entry, fs=800, label='faster', skip=1)
    figures = viewer.plot_figures([entry, faster], bands, [mask], scale=scale)
    try:
        assert all(np.all(line.get_xdata() > 0)
                   for ax in figures['roi_spectra'].axes for line in ax.lines)
        spectra_axes = figures['roi_spectra'].axes
        assert len(spectra_axes) == 2
        assert spectra_axes[0].get_shared_x_axes().joined(*spectra_axes)
        assert spectra_axes[0].get_xlim() == spectra_axes[1].get_xlim()
        assert 'faster' in spectra_axes[0].get_ylabel()
        assert all(ax.get_xscale() == ('log' if scale == 'loglog' else 'linear')
                   for ax in spectra_axes)
        assert 'faster' in figures['moment_images'].axes[0].get_ylabel()
        axes = figures['moment_images'].axes
        assert axes[0].images[0].get_clim() == axes[len(bands)].images[0].get_clim()
        paths = viewer.save_figures(figures, tmp_path / 'exports')
        assert len(paths) == 48
        assert {p.name for p in paths} >= {'roi_regions.png', 'roi_regions.eps'}
        assert all(p.stat().st_size > 100 for p in paths)
    finally:
        for figure in figures.values():
            plt.close(figure)


def test_cli_single_panel(recording, tmp_path):
    source, _, mask, *_ = recording
    viewer.main([str(source), '--mask', str(mask), '--band', '50', '100',
                 '--output-dir', str(tmp_path / 'cli'), '--no-show',
                 '--plots', *viewer.DEFAULT_PLOTS])
    assert {p.name for p in (tmp_path / 'cli').iterdir()} == {'res.h5'} | {
        f'{name}.{extension}' for name in (
            'roi_moment0_time_traces', 'roi_f_rms', 'roi_moment0_minus_inpainted', 'roi_spectra')
        for extension in ('png', 'eps')}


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
    b['spectra'] = [(frequency * 2, power) for frequency, power in b['spectra']]
    figures = viewer.plot_figures([a, b], [(50, 100)], labels)
    try:
        regions = figures['roi_regions'].axes
        assert len(regions) == 4
        assert regions[0].get_ylabel().startswith('b\n')
        assert [ax.get_title() for ax in regions[:2]] == labels
        assert any(text.get_text() == 'ROI mask unavailable' for text in regions[3].texts)
        # Each panel highlights only that recording's corresponding ROI.
        first = regions[0].images[0].get_array()
        assert np.any(first[b['masks'][0], 0] != first[b['masks'][0], 1])
        assert np.all(first[~b['masks'][0], 0] == first[~b['masks'][0], 1])
        axes = figures['roi_spectra'].axes
        assert len(axes) == 2
        assert axes[0].get_shared_x_axes().joined(*axes)
        assert axes[0].get_xlim()[1] >= b['spectra'][0][0][-1]
        assert axes[0].get_title() == ''
        assert axes[0].get_legend() is None
        assert [len(ax.lines) for ax in axes] == [2, 1]
        assert [line.get_color() for line in axes[0].lines] == ['darkred', 'darkblue']
        assert [line.get_color() for line in axes[1].lines] == ['darkred']
        assert all(line.get_linestyle() == '-' for ax in axes for line in ax.lines)
        assert axes[0].get_ylabel().startswith('b\n')
        assert axes[1].get_ylabel().startswith('a\n')
        assert axes[1].get_xlabel() == '|Frequency| (Hz)'
        np.testing.assert_array_equal(axes[0].lines[0].get_ydata(), b['spectra'][0][1][1:])
        traces = figures['roi_moment0_time_traces'].axes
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
        captured['title'] = figures['roi_regions'].axes[0].get_ylabel()
        return []

    monkeypatch.setattr(viewer, 'save_figures', capture)
    args = [str(source), '--band', '50', '100', '--no-show', '--all-plots',
            '--output-dir', str(tmp_path / 'figures')]
    if use_config:
        monkeypatch.setattr(viewer, 'MASK_PATHS_BY_RECORDING', {str(source): [artery]})
    else:
        args += ['--mask-set', str(artery)]
    viewer.main(args)
    assert captured['title'].startswith(source.stem + '\n')


@pytest.mark.parametrize('fs,n', [(37000, 256), (74000, 512), (111000, 768)])
def test_half_open_bands_match_pipeline(recording, fs, n):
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
        if high > fs / 2:
            expected = np.zeros_like(expected, dtype=bool)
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


def test_signed_quadratic_difference_preserves_sign_and_invalid_values():
    actual = viewer.signed_quadratic_difference(
        np.array([5., 3., 4., np.nan]), np.array([3., 5., 4., 1.]))
    np.testing.assert_allclose(actual, [4., -4., 0., np.nan])


def test_mean_background_averages_finite_frames_per_pixel(recording, monkeypatch):
    source, path, mask, *_ = recording
    add_estimator_moments(path)
    frames = np.array([[[1., np.nan, np.nan], [2., 4., 6.]],
                       [[3., 8., np.nan], [4., 6., 8.]],
                       [[5., 10., np.nan], [6., 8., 10.]]])
    pending = iter(frames)
    monkeypatch.setattr(viewer, 'inpaint_estimator', lambda *args: next(pending))
    entry = viewer.load_recording(source, [mask], [(50, 100)],
        plots=['sigma_proxy_inpainted_background_image'], progress=False)
    np.testing.assert_allclose(entry['background_images']['sigma_proxy'][0],
                               [[3., 9., np.nan], [4., 6., 8.]])
    faster = dict(entry, fs=800, label='faster', background_images={
        **entry['background_images'], 'sigma_proxy': [frames[0]]})
    figures = viewer.plot_figures([entry, faster], [(50, 100)], [mask],
                                  plots=['sigma_proxy_inpainted_background_image'])
    try:
        panels = [ax for ax in next(iter(figures.values())).axes if ax.images]
        assert len(panels) == 2
        assert panels[0].get_ylabel().startswith('faster\n')
        assert panels[0].images[0].get_clim() == panels[1].images[0].get_clim()
    finally:
        for figure in figures.values():
            plt.close(figure)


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
    assert calls == [5] * 15
    np.testing.assert_allclose(entry['moment1_traces'][0]['values'][0], moments[1][:, :, 0].mean(axis=1))
    for name in viewer.ESTIMATOR_REQUIREMENTS:
        expected_background = np.mean([
            viewer.estimator_maps({order: data[t] for order, data in enumerate(moments)})[name] - 2
            for t in range(3)], axis=0)
        np.testing.assert_allclose(entry['background_images'][name][0], expected_background)
        for t in range(3):
            image = viewer.estimator_maps({order: data[t] for order, data in enumerate(moments)})[name]
            np.testing.assert_allclose(entry['estimator_traces'][name][0]['values'][:, t],
                                       viewer.roi_means(image, masks))
        np.testing.assert_allclose(entry['corrected_traces'][name][0]['values'], 2)
        np.testing.assert_allclose(entry['background_traces'][name][0]['values'],
                                   entry['estimator_traces'][name][0]['values'] - 2)
        np.testing.assert_allclose(entry['estimator_traces'][name][0]['time'], [0, .1, .2])
    for t in range(3):
        sigma = viewer.estimator_maps({order: data[t] for order, data in enumerate(moments)})['sigma_proxy']
        expected = np.sign(sigma - (sigma - 2)) * np.sqrt(np.abs(sigma ** 2 - (sigma - 2) ** 2))
        np.testing.assert_allclose(entry['corrected_traces']['v_proxy'][0]['values'][:, t],
                                   viewer.roi_means(expected, masks))
    figures = viewer.plot_figures([entry], [(50, 100)], ['first', 'second'])
    try:
        assert len(figures) == 25
        for name in viewer.SIGNAL_REQUIREMENTS:
            ax = figures[f'{name}_inpainted_background_image'].axes[0]
            np.testing.assert_allclose(ax.images[0].get_array(), entry['background_images'][name][0])
        np.testing.assert_allclose(figures['roi_v_proxy'].axes[0].lines[0].get_ydata(),
                                   entry['corrected_traces']['v_proxy'][0]['values'][0])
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
    entry = viewer.load_recording(source, [mask], [(50, 100)], refetch=True)
    assert entry['estimator_traces']['f_rms'] == [None]
    assert entry['estimator_traces']['sigma_proxy'] == [None]
    assert entry['background_traces']['f_rms'] == [None]
    assert entry['estimator_traces']['f_avg'][0] is not None
    with h5py.File(path, 'r+') as handle:
        del handle['moment1_range_3_50.0_1e2']
        handle['moment1_range_3_50.0_1e2'] = np.ones((2, 2, 3))
    with pytest.raises(ValueError, match='incompatible moment shapes'):
        viewer.load_recording(source, [mask], [(50, 100)], refetch=True)


def test_unqualified_moment_fallback_checks_bounds(recording):
    _, path, *_ = recording
    with h5py.File(path, 'r+') as handle:
        handle['moment1'] = np.ones((3, 2, 3))
        parameters = json.loads(handle['HD_parameters'][()])
        assert viewer.matching_moment(handle, parameters, (100, 200), 1) == 'moment1'
        assert viewer.matching_moment(handle, parameters, (50, 100), 1) is None


def test_moment0_background_and_difference_without_higher_moments(recording, monkeypatch):
    source, _, mask, _, moment = recording

    def constant_background(image, combined, radius):
        np.testing.assert_array_equal(combined, viewer.load_mask(mask, image.shape))
        return np.full(image.shape, 2.5)

    monkeypatch.setattr(viewer, 'inpaint_estimator', constant_background)
    bands = [(50, 100), (1, 2)]
    entry = viewer.load_recording(source, [mask], bands)
    expected = moment[:, :, 0].mean(axis=1)
    np.testing.assert_allclose(entry['background_traces']['moment0'][0]['values'], 2.5)
    np.testing.assert_allclose(entry['corrected_traces']['moment0'][0]['values'][0], expected - 2.5)
    assert entry['corrected_traces']['moment0'][0]['values'][0, 0] < 0
    assert entry['corrected_traces']['moment0'][1] is None
    assert entry['background_traces']['moment0'][1] is None
    figures = viewer.plot_figures([entry], bands, ['roi'])
    try:
        ax = figures['roi_moment0_minus_inpainted'].axes[0]
        np.testing.assert_allclose(ax.lines[0].get_ydata(), expected - 2.5)
        assert 'raw moment0 units' in ax.get_ylabel()
        assert 'Hz' not in ax.get_ylabel().splitlines()[-1]
        ax = figures['roi_moment0_inpainted_background'].axes[0]
        np.testing.assert_allclose(ax.lines[0].get_ydata(), 2.5)
    finally:
        for figure in figures.values():
            plt.close(figure)


def test_dataset_cache_reuse_refresh_and_band_selection(recording, tmp_path, monkeypatch):
    source, path, mask, *_ = recording
    cache_dir = tmp_path / 'cache'
    bands = [(50, 100)]
    with h5py.File(path, 'r+') as handle:
        handle['unrelated_large_dataset'] = np.ones((10, 10))
    original = viewer.load_recording(source, [mask], bands, cache_dir=cache_dir)
    cached = viewer.cache_datasets(path, bands, cache_dir)
    assert {p.name for p in cached.iterdir()} == {
        'manifest.json', 'HD_parameters.npy', 'averaged_spectrogram.npy',
        'moment0_range_7_5e1_100.0.npy'}
    array = np.load(cached / 'averaged_spectrogram.npy', mmap_mode='r', allow_pickle=False)
    assert isinstance(array, np.memmap)
    np.testing.assert_array_equal(array, recording[3])
    array._mmap.close()
    cache_mtime = (cached / 'manifest.json').stat().st_mtime_ns
    real_file = h5py.File

    def forbid_source_open(filename, *args, **kwargs):
        assert Path(filename).resolve() != path.resolve()
        return real_file(filename, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(h5py, 'File', forbid_source_open)
        rerun = viewer.load_recording(source, [mask], bands, cache_dir=cache_dir)
    assert (cached / 'manifest.json').stat().st_mtime_ns == cache_mtime
    np.testing.assert_allclose(rerun['images'], original['images'])
    np.testing.assert_allclose(rerun['traces'][0]['values'], original['traces'][0]['values'])
    assert rerun['path'] == path
    with h5py.File(path, 'r+') as handle:
        handle['moment0_range_7_5e1_100.0'][:] = 123
        handle['new_dataset'] = np.ones(100)  # Ensure source size changes too.
    stale = viewer.load_recording(source, [mask], bands, cache_dir=cache_dir)
    np.testing.assert_array_equal(stale['traces'][0]['values'], original['traces'][0]['values'])
    refreshed = viewer.load_recording(source, [mask], bands, cache_dir=cache_dir, refetch=True)
    np.testing.assert_allclose(refreshed['traces'][0]['values'], 123)
    refreshed_cache = viewer.cache_datasets(path, bands, cache_dir)
    assert refreshed_cache == cached
    dataset_mtime = (cached / 'moment0_range_7_5e1_100.0.npy').stat().st_mtime_ns
    wider = viewer.cache_datasets(path, bands + [(100, 200)], cache_dir)
    assert wider == cached
    assert (cached / 'moment0_range_7_5e1_100.0.npy').stat().st_mtime_ns == dataset_mtime
    assert (wider / 'moment0.npy').is_file()
    assert viewer.cache_datasets(path, bands, None) == path
    # Existing files are trusted until an explicit refetch, even if damaged.
    (refreshed_cache / 'averaged_spectrogram.npy').write_bytes(b'broken')
    viewer.cache_datasets(path, bands, cache_dir)
    assert (refreshed_cache / 'averaged_spectrogram.npy').read_bytes() == b'broken'
    viewer.cache_datasets(path, bands, cache_dir, refetch=True)
    np.testing.assert_array_equal(np.load(refreshed_cache / 'averaged_spectrogram.npy'), recording[3])
    assert set(cache_dir.iterdir()) == {cached}


def test_anatomical_colors_in_all_roi_plots(recording):
    source, path, mask, *_ = recording
    add_estimator_moments(path)
    labels = ['retinal_arteries', 'choroidal_arteries', 'retinal_veins']
    expected = ['darkred', 'red', 'darkblue']
    entry = viewer.load_recording(source, [mask] * 3, [(50, 100)])
    figures = viewer.plot_figures([entry], [(50, 100)], labels)
    try:
        from matplotlib.colors import to_rgb
        for name, figure in figures.items():
            if name in ('moment_images', 'roi_regions') or name.endswith('_background_image'):
                continue
            assert all(ax.get_legend() is None for ax in figure.axes)
            assert [line.get_color() for line in figure.axes[0].lines] == expected
        for i, ax in enumerate(figures['roi_regions'].axes):
            rgb = ax.images[0].get_array()
            highlighted = rgb[entry['masks'][i]]
            color = np.asarray(to_rgb(expected[i]))
            np.testing.assert_allclose(highlighted, np.broadcast_to(color, highlighted.shape))
            np.testing.assert_array_equal(rgb[~entry['masks'][i]], 0)
        assert viewer.roi_color('37_RETINAL_ARTERIES.png', 9) == 'darkred'
    finally:
        for figure in figures.values():
            plt.close(figure)


@pytest.mark.parametrize('plots,orders,telea_calls,expected', [
    (viewer.DEFAULT_PLOTS, {0, 2}, 3,
     {'roi_moment0_time_traces', 'roi_f_rms', 'roi_moment0_minus_inpainted', 'roi_spectra'}),
    (['f_avg'], {0, 1}, 0, {'roi_f_avg'}),
    (['f_rms_minus_inpainted'], {0, 2}, 3, {'roi_f_rms_minus_inpainted'}),
    (['v_proxy'], {0, 2}, 3, {'roi_v_proxy'}),
    (['sigma_proxy_inpainted_background_image'], {0, 2}, 3,
     {'sigma_proxy_inpainted_background_image'}),
    (['moment1'], {1}, 0, {'roi_moment1_time_traces'}),
    (['regions'], set(), 0, {'roi_regions'}),
])
def test_plot_selection_limits_cache_and_computation(recording, tmp_path, monkeypatch,
                                                    plots, orders, telea_calls, expected):
    source, path, mask, *_ = recording
    add_estimator_moments(path)
    calls = []

    def background(image, combined, radius):
        calls.append(image.copy())
        return image - 2

    monkeypatch.setattr(viewer, 'inpaint_estimator', background)
    entry = viewer.load_recording(source, [mask], [(50, 100)],
                                  cache_dir=tmp_path / 'selected', plots=plots, progress=False)
    assert len(calls) == telea_calls
    cache = next((tmp_path / 'selected').iterdir())
    names = {p.stem for p in cache.glob('*.npy')}
    assert ('averaged_spectrogram' in names) == ('spectra' in plots)
    assert ('spectrum_shape' in names) == ('spectra' not in plots)
    assert {order for order in range(3) if any(name.startswith(f'moment{order}') for name in names)} == orders
    figures = viewer.plot_figures([entry], [(50, 100)], ['retinal_arteries'], plots=plots)
    try:
        assert set(figures) == expected
    finally:
        for figure in figures.values():
            plt.close(figure)


@pytest.mark.parametrize('show', [False, True])
def test_cli_display_is_opt_in(recording, tmp_path, monkeypatch, show):
    source, _, mask, *_ = recording
    shown, saved = [], []
    monkeypatch.setattr(plt, 'show', lambda: shown.append(True))

    def capture(figures, output):
        saved.extend(figures)
        return []

    monkeypatch.setattr(viewer, 'save_figures', capture)
    try:
        viewer.main([str(source), '--mask', str(mask), '--band', '50', '100',
                     '--output-dir', str(tmp_path / 'figures'),
                     '--no-progress', *(['--show'] if show else [])])
        assert bool(shown) == show
        assert set(saved) == {'moment_images', 'roi_regions', 'roi_spectra', 'roi_v_proxy',
                             *(f'{name}_inpainted_background_image' for name in viewer.SIGNAL_REQUIREMENTS),
                             'roi_moment0_time_traces',
                             *(f'roi_{name}' for name in viewer.ESTIMATOR_REQUIREMENTS),
                             *(f'roi_{name}_{suffix}' for name in viewer.SIGNAL_REQUIREMENTS
                               for suffix in ('minus_inpainted', 'inpainted_background'))}
    finally:
        plt.close('all')


def test_results_roundtrip_preserves_all_plotting_data(recording, tmp_path):
    source, path, mask, *_ = recording
    add_estimator_moments(path)
    bands = [(50, 100), (200, 300)]
    entry = viewer.load_recording(source, [mask, None], bands, progress=False)
    results_path = tmp_path / 'results' / 'res.h5'
    viewer.save_results(results_path, [entry], bands, ['artery', 'missing'], 'moment0')
    results = viewer.load_results(results_path)

    def compare(expected, actual):
        if isinstance(expected, dict):
            assert expected.keys() == actual.keys()
            for key in expected:
                compare(expected[key], actual[key])
        elif isinstance(expected, (list, tuple)):
            assert type(expected) is type(actual)
            assert len(expected) == len(actual)
            for first, second in zip(expected, actual):
                compare(first, second)
        elif isinstance(expected, np.ndarray):
            assert expected.dtype == actual.dtype
            np.testing.assert_array_equal(expected, actual)
        else:
            assert expected == actual

    compare(dict(entries=[entry], bands=bands, roi_labels=['artery', 'missing'],
                 mode='moment0'), results)


@pytest.mark.parametrize('flag', ['--plot_only', '--plot-only'])
def test_plot_only_uses_results_without_sources(recording, tmp_path, monkeypatch, flag):
    source, path, mask, *_ = recording
    add_estimator_moments(path)
    output = tmp_path / 'figures'
    saved = []
    monkeypatch.setattr(viewer, 'save_figures', lambda figures, output: saved.append(set(figures)) or [])
    # A limited figure selection must still persist data for every other figure.
    viewer.main([str(source), '--mask', str(mask), '--band', '50', '100',
                 '--plots', 'spectra', '--no-progress', '--output-dir', str(output)])
    assert saved == [{'roi_spectra'}]
    results_path = output / 'res.h5'
    original_bytes = results_path.read_bytes()
    source.unlink()
    path.unlink()
    mask.unlink()

    def forbid_compute(*args, **kwargs):
        raise AssertionError('Plot-only must not read sources or recompute')

    monkeypatch.setattr(viewer, 'load_recording', forbid_compute)
    monkeypatch.setattr(viewer, 'prepare_mask_sets', forbid_compute)
    monkeypatch.setattr(viewer, 'save_results', forbid_compute)
    viewer.main([flag, '--output-dir', str(output), '--scale', 'linear'])
    assert len(saved[-1]) == 25
    assert 'roi_moment1_time_traces' in saved[-1]
    assert 'moment_images' in saved[-1]
    assert results_path.read_bytes() == original_bytes


def test_compute_progress_can_be_disabled(recording, capsys):
    source, _, mask, *_ = recording
    viewer.load_recording(source, [mask], [(50, 100)], cache_dir=None,
                          plots=viewer.DEFAULT_PLOTS, progress=True)
    assert 'Compute 50-100 Hz' in capsys.readouterr().err
    viewer.load_recording(source, [mask], [(50, 100)], cache_dir=None,
                          plots=viewer.DEFAULT_PLOTS, progress=False)
    assert 'Compute' not in capsys.readouterr().err


def test_legacy_npy_cache_is_reused_without_source_access(recording, tmp_path, monkeypatch):
    source, path, mask, spectrum, moment = recording
    cache_dir = tmp_path / 'cache'
    legacy = cache_dir / 'previous-selection-cache'
    legacy.mkdir(parents=True)
    with h5py.File(path, 'r') as handle:
        parameters = json.loads(handle['HD_parameters'][()])
    arrays = {'HD_parameters': np.asarray(json.dumps(parameters)),
              'averaged_spectrogram': spectrum, 'moment0_range_7_5e1_100.0': moment}
    metadata = {}
    for name, array in arrays.items():
        np.save(legacy / f'{name}.npy', array, allow_pickle=False)
        metadata[name] = dict(shape=list(array.shape), dtype=array.dtype.str)
    old_identity = json.dumps([str(path.resolve()), [(50, 100)], [0, 1, 2], True])
    (legacy / 'manifest.json').write_text(json.dumps(dict(
        source=str(path.resolve()), datasets=metadata,
        source_signature=json.dumps([2, old_identity, 1, 1]))), encoding='utf-8')

    def forbid_source(*args, **kwargs):
        raise AssertionError('Existing cache must not open the source')

    monkeypatch.setattr(h5py, 'File', forbid_source)
    entry = viewer.load_recording(source, [mask], [(50, 100)], cache_dir=cache_dir, progress=False)
    np.testing.assert_array_equal(entry['traces'][0]['values'][0], moment[:, :, 0].mean(axis=1))
    # Switching plots/estimators/bands reuses the same arrays without a source read.
    entry = viewer.load_recording(source, [mask], [(50, 100), (1, 2)], cache_dir=cache_dir,
                                  plots=['spectra'], progress=False)
    np.testing.assert_allclose(entry['spectra'][0][1],
                               viewer.fold_spectrum(spectrum[:, :, 0].mean(axis=1), entry['fs'])[1])


@pytest.mark.parametrize('use_cache', [False, True])
def test_bands_exceeding_nyquist_are_not_cached_computed_or_displayed(recording, tmp_path, use_cache):
    source, path, mask, *_ = recording
    add_estimator_moments(path)
    bands = [(50, 100), (150, 250), (200, 300)]  # Effective Nyquist is 200 Hz.
    with h5py.File(path, 'r+') as handle:
        for low, high in bands[1:]:
            for order in range(3):
                # Invalid shapes prove unsupported datasets are never processed.
                handle[f'moment{order}_range_8_{low}_{high}'] = np.ones(2)
    cache_dir = tmp_path / 'cache' if use_cache else None
    entry = viewer.load_recording(source, [mask], bands, cache_dir=cache_dir, progress=False)
    assert entry['traces'][0] is not None
    assert entry['traces'][1:] == [None, None]
    for name in viewer.SIGNAL_REQUIREMENTS:
        assert entry['estimator_traces'][name][1:] == [None, None]
    if use_cache:
        cached_files = [p.name for p in cache_dir.rglob('*.npy')]
        assert not any('_150_250' in name or '_200_300' in name for name in cached_files)
    figures = viewer.plot_figures([entry], bands, ['retinal_arteries'])
    try:
        for name, figure in figures.items():
            if name in ('roi_spectra', 'roi_regions'):
                continue
            for ax in figure.axes[1:3]:
                assert not ax.axison
                assert not ax.texts
                assert not ax.lines
                assert ax.get_title() == ''
    finally:
        for figure in figures.values():
            plt.close(figure)
