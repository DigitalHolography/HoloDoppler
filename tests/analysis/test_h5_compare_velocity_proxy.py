"""Check recording-specific Nyquist bands, region masks, and exported artifacts."""
import csv
import json

import h5py
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image
import pytest

from scripts.h5_exploration import h5_compare_velocity_proxy as comparison


def make_recording(folder, fs, skip=1, typo=False):
    folder.mkdir()
    path = folder / 'source.h5'
    parameters = dict(sampling_freq=fs, skip_every=skip, batch_size=8,
                      batch_stride=800, spectrogram_frequency_binning=1)
    power = np.ones((3, 8, 6, 6))
    power[:, 1:4, 2:4, 2:4] *= np.arange(2, 5)[:, None, None, None]
    mask = folder / 'artery.png'
    pixels = np.zeros((6, 6), dtype=np.uint8)
    pixels[2:4, 2:4] = 255
    Image.fromarray(pixels).save(mask)
    with h5py.File(path, 'w') as handle:
        handle['HD_parameters'] = json.dumps(parameters)
        handle['spectrograms'] = power
        handle['averaged_sptrogram' if typo else 'averaged_spectrogram'] = power.mean(axis=0)
    return path, mask, power


def test_band_means_and_nyquist_clipping(tmp_path):
    path, _, power = make_recording(tmp_path / 'a', 160000, skip=2, typo=True)
    images = comparison.mean_band_images(path, [(10000, 20000), (20000, 60000), (50000, 75000)])
    assert images['fs_eff'] == 80000
    np.testing.assert_array_equal(images['selected_bins'], [2, 4, 0])
    np.testing.assert_allclose(images['images'][0], power.mean(axis=0)[[1, 7]].mean(axis=0))
    np.testing.assert_allclose(images['images'][1], power.mean(axis=0)[[2, 3, 5, 6]].mean(axis=0))
    assert np.isnan(images['images'][2]).all()
    assert 'Clipped at Nyquist: 40 kHz' in comparison.band_title(images, 1)
    assert 'No frequency bins' in comparison.band_title(images, 2)


def test_analyze_uses_original_estimator_and_effective_nyquist(tmp_path):
    path, mask, _ = make_recording(tmp_path / 'a', 160000, skip=2)
    result = comparison.analyze(path, [mask], ['artery'], 6000, [(1000, 20000)], 3, False)
    independent = comparison.compute_results(path, [mask], ['artery'], ['#0072B2'],
                                             [(6000, 40000)], 3, False)
    np.testing.assert_array_equal(result['bands'], [[6000, 40000]])
    np.testing.assert_allclose(result['traces']['velocity_proxy'], independent['traces']['velocity_proxy'])
    with h5py.File(path) as handle:
        power = handle['spectrograms'][:]
    selected = result['selections'][0]
    m0 = power[:, selected].sum(axis=1)
    m2 = np.einsum('f,tfyx->tyx', result['frequencies_hz'][selected] ** 2, power[:, selected])
    roi = result['masks'][0]
    np.testing.assert_allclose(result['traces']['moment_2'][0, 0], m2[:, roi].mean(axis=1))
    np.testing.assert_allclose(result['traces']['m2_over_mean_m0_xy'][0, 0],
                               m2[:, roi].mean(axis=1) / m0.mean(axis=(1, 2)))
    with pytest.raises(ValueError, match='below Nyquist'):
        comparison.analyze(path, [mask], ['artery'], 40000, [(1000, 20000)], 3, False)


def test_cli_two_recordings_exports(tmp_path):
    a, mask_a, _ = make_recording(tmp_path / 'a', 80000)
    b, mask_b, _ = make_recording(tmp_path / 'b', 160000)
    # Different mask for the second recording, to catch accidental shared-mask use.
    pixels = np.zeros((6, 6), dtype=np.uint8)
    pixels[1:3, 1:3] = 255
    Image.fromarray(pixels).save(mask_b)
    comparison.main([str(a), str(b), '--mask-set', str(mask_a), '--mask-set', str(mask_b),
                     '--region-labels', 'artery', '--image-band', '10000', '20000', '--no-progress',
                     '--both-recordings', '--output-dir', str(tmp_path / 'exports')])
    expected = {'velocity_proxy_regions', 'comparison_region_01'}
    for i, (path, mask, nyquist) in enumerate([(a, mask_a, 40000), (b, mask_b, 80000)]):
        directory = tmp_path / 'exports' / f'recording_{i + 1}'
        for extension in ('png', 'eps'):
            expected_files = expected | ({'mean_image_10000_20000_hz'} if extension == 'png' and i == 0 else set())
            assert {p.stem for p in directory.glob(f'*.{extension}')} == expected_files
            assert all(p.stat().st_size > 0 for p in directory.glob(f'*.{extension}'))
        from scripts.h5_exploration.h5_estimate_velocity_proxy import load_results
        result = load_results(directory / 'velocity_proxy_results.h5')
        np.testing.assert_array_equal(result['bands'], [[6000, nyquist]])
        np.testing.assert_array_equal(result['masks'][0], np.asarray(Image.open(mask)) > 0)
        assert not list(directory.glob('*.csv'))
        assert not list(directory.glob('*.json'))
    assert not plt.get_fignums()


def test_first_only_and_raw_grayscale(tmp_path, monkeypatch):
    path, mask, _ = make_recording(tmp_path / 'a', 80000)
    monkeypatch.setattr(comparison, 'RECORDING_PATHS', [path, tmp_path / 'held.h5'])
    monkeypatch.setattr(comparison, 'MASK_SETS', [[mask], [tmp_path / 'held.png']])
    monkeypatch.setattr(comparison, 'REGION_LABELS', ['retinal_arteries'])
    output = tmp_path / 'signals'
    comparison.main(['--output-dir', str(output), '--image-band', '10000', '20000', '--no-progress'])
    with Image.open(output / 'mean_image_10000_20000_hz.png') as image:
        assert image.size == (6, 6)
        assert image.mode in ('I;16', 'I')
        pixels = np.asarray(image)
        assert pixels.min() == 0 and pixels.max() == 65535
    assert not list(output.glob('mean_image*.eps'))
    assert not list(output.glob('comparison*'))
    assert not list(output.glob('*.csv'))
    assert (output / 'retinal_arteries_signals.png').is_file()


def test_recording_path_resolution(tmp_path):
    folder = tmp_path / 'capture' / 'capture_HD' / 'h5'
    folder.mkdir(parents=True)
    (folder / 'data.h5').touch()
    recording = tmp_path / 'capture.cine'
    assert comparison.resolve_h5(recording) == folder / 'data.h5'
    assert comparison.output_directory(recording) == tmp_path / 'capture' / 'velocity_proxy'
    (folder / 'extra.h5').touch()
    with pytest.raises(ValueError, match='exactly one H5'):
        comparison.resolve_h5(recording)
